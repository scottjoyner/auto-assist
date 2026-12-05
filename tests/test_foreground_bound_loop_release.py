from dataclasses import replace
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from assistx.foreground_bound_loop_release import ForegroundPauseRelease,QuiescenceProof,canonical,_DOMAIN
from assistx.execution_control import ExecutionControlPlane
from test_execution_control import Neo

DOC=dict(schema="assistx-foreground-claim-quiescence.v1",authority_id="resource-owner",authority_generation=2,
    task_id="back",claim_id="claim",agent_id="agent",foreground_id="front",owner_issuer="fixture",
    owner_subject="owner",generation=1,cid="agentloop:"+"a"*64,pause_requested_at_ms=99000,
    census_sha256="b"*64,checkpoint_sha256="c"*64,issued_at_ms=99500,expires_at_ms=105000)

@pytest.fixture
def lab():
    key=Ed25519PrivateKey.generate()
    clock=[100000]
    observed=[]
    def census(raw):
        observed.append(raw)
        return True
    release=ForegroundPauseRelease(authority_id="resource-owner",authority_generation=2,
        owner_key=key.public_key(),verify_census=census,clock_ms=lambda:clock[0])
    def sign(doc=DOC,*,raw=None):
        raw=canonical(doc) if raw is None else raw
        return QuiescenceProof(raw,key.sign(_DOMAIN+raw))
    return release,sign,clock,observed

def test_exact_signed_release_still_requires_graph_cas(lab):
    release,sign,_,observed=lab
    proof=sign()
    neo=Neo({"task_id":"back"})
    assert release.finalize(neo,proof)
    assert observed==[proof.document]
    query,params=neo.session.calls[0]
    for guard in ("t.claim_id=$claim_id","t.foreground_pause_generation=$generation",
                  "t.foreground_pause_cid=$cid","t.preemption_requested_at_ts=$pause_requested_at_ms",
                  "t.owner_subject=$owner_subject","f.owner_subject=$owner_subject",
                  "t.foreground_pause_release_sha256 IS NULL","$expires_at_ms > timestamp()"):
        assert guard in query
    assert "t.status='PAUSED'" in query and "t.status='READY'" not in query
    assert params["checkpoint_sha256"]==DOC["checkpoint_sha256"]
    assert not release.finalize(Neo(None),proof)

@pytest.mark.parametrize("field,value",[
    ("authority_generation",True),("authority_generation",3),("task_id","front"),
    ("generation",True),("cid","invalid"),("census_sha256","bad"),
    ("checkpoint_sha256","bad"),("issued_at_ms",100001),("expires_at_ms",100000),
    ("pause_requested_at_ms",100000),("extra","private")])
def test_invalid_even_when_signed_never_touches_graph(lab,field,value):
    release,sign,_,observed=lab
    neo=Neo()
    assert not release.finalize(neo,sign({**DOC,field:value}))
    assert not neo.session.calls and not observed

def test_forged_duplicate_or_incomplete_census_refused(lab):
    release,sign,_,observed=lab
    neo=Neo()
    proof=sign()
    assert not release.finalize(neo,replace(proof,signature=b"x"*64))
    assert not release.finalize(neo,sign(raw=b'{"task_id":"back",'+proof.document[1:]))
    assert not observed
    for value in (False,1,None):
        release.verify_census=lambda _:value
        assert not release.finalize(neo,proof)
    assert not neo.session.calls

def test_stale_after_independent_check_never_writes(lab):
    release,sign,clock,_=lab
    def slow(_):
        clock[0]+=2001
        return True
    release.verify_census=slow
    neo=Neo()
    assert not release.finalize(neo,sign())
    assert not neo.session.calls

def test_legacy_migration_remains_blocked():
    neo=Neo(None)
    assert not ExecutionControlPlane().migrate(neo,"back","agent2","operator")["migrated"]
    assert "t.foreground_pause_request_id IS NULL" in neo.session.calls[0][0]
