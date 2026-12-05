"""Real witnessed ledger census tests; no production custody or keys."""
from dataclasses import replace
import sqlite3

import pytest

from assistx.closed_claim_attempt_census import read_closed_claim_census,verify_resolved_claim
from assistx.inference_attempt_ledger import AttemptDenied
from test_inference_attempt_recovery import recoverable
from test_inference_attempt_witness import anchored
from test_inference_dispatch_fence import lab,args


def close_claim(recoverable):
    ledger,token,grant,binding,witness,_=recoverable
    ledger.reserve(token,**args(binding))
    ledger.consume_dispatch(token,**args(binding))
    ledger.reserve(token,**args(binding,request_id="r2"))
    ledger.revoke(grant)
    return read_closed_claim_census(ledger,grant)


def test_exact_revoked_census_is_read_only_and_stable(recoverable):
    ledger,token,grant,binding,witness,_=recoverable
    census=close_claim(recoverable)
    assert len(census.attempts)==2
    assert census.attempts[0].consumed_at_ms is not None
    assert census.attempts[1].consumed_at_ms is None
    assert [a.attempt for a in census.attempts]==[1,2]
    before=ledger.path.read_bytes()
    gen=witness.generation
    assert read_closed_claim_census(ledger,grant)==census
    assert witness.generation==gen and ledger.path.read_bytes()==before
    with pytest.raises(AttemptDenied):
        ledger.consume_dispatch(token,**args(binding,request_id="r2"))
    with pytest.raises(AttemptDenied):
        ledger.reserve(token,**args(binding,request_id="r3"))
    assert read_closed_claim_census(ledger,grant)==census


def test_active_or_mismatched_claim_cannot_establish_census(recoverable):
    ledger,token,grant,binding,witness,_=recoverable
    with pytest.raises(AttemptDenied):read_closed_claim_census(ledger,grant)
    ledger.revoke(grant)
    with pytest.raises(AttemptDenied):read_closed_claim_census(ledger,replace(grant,owner_subject="other"))
    assert read_closed_claim_census(ledger,grant).attempts==()


def test_every_consumed_attempt_requires_exact_evidence(recoverable):
    ledger,_,grant,_,_,_=recoverable
    census=close_claim(recoverable)
    seen=[]
    def consumed(c,a):
        seen.append(a)
        return c==census
    kw=dict(ledger=ledger,grant=grant,census_sha256=census.sha256,checkpoint_sha256="b"*64,
            verify_consumed=consumed,verify_claim_custody=lambda c:c==census,
            verify_checkpoint=lambda c,h:c==census and h=="b"*64)
    assert verify_resolved_claim(**kw)
    assert seen==[census.attempts[0]]
    for field in ("verify_consumed","verify_claim_custody","verify_checkpoint"):
        for value in (False,1,None):
            assert not verify_resolved_claim(**{**kw,field:lambda *a:value})
    assert not verify_resolved_claim(**{**kw,"census_sha256":"c"*64})


def test_legacy_unbound_attempt_is_not_resolved(recoverable):
    ledger,token,grant,binding,witness,_=recoverable
    parameters=args(binding)
    parameters.pop("dispatch")
    ledger.reserve(token,**parameters)
    ledger.revoke(grant)
    with pytest.raises(AttemptDenied):read_closed_claim_census(ledger,grant)


def test_rollback_or_tampering_is_detected(recoverable):
    ledger,_,grant,_,_,_=recoverable
    close_claim(recoverable)
    with sqlite3.connect(ledger.path) as db:
        db.execute("UPDATE grants SET spent=0")
    with pytest.raises(AttemptDenied):read_closed_claim_census(ledger,grant)


def test_witness_changes_during_verification(recoverable,monkeypatch):
    ledger,_,grant,_,witness,_=recoverable
    census=close_claim(recoverable)
    def fail(*_):
        raise OSError("synthetic witness outage")
    def custody(_):
        monkeypatch.setattr(witness,"read",fail)
        return True
    assert not verify_resolved_claim(ledger=ledger,grant=grant,census_sha256=census.sha256,
        checkpoint_sha256="b"*64,verify_consumed=lambda *_:True,verify_claim_custody=custody,
        verify_checkpoint=lambda *_:True)
