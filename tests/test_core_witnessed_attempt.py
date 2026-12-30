import sqlite3,time
from dataclasses import replace
from pathlib import Path
import pytest
from assistx.inference_attempt_ledger import SCHEMA,AttemptDenied,ClaimGrant,DurableAttemptLedger,DispatchBinding
from assistx.inference_attempt_witness import state_root
from assistx.inference_attempt_recovery import RecoverableWitnessedAttemptLedger
from assistx.core_witnessed_attempt import CoreWitnessedAttemptConsumer
from test_inference_attempt_witness import SyntheticWitness
from test_core_physical_broker import rig,occupied,INK,QWEN  # noqa: F401

@pytest.fixture
def authority(rig,tmp_path):
    root=tmp_path/"attempt-authority";root.mkdir(mode=0o700)
    path=root/"attempts.sqlite";capsules=root/"capsules";capsules.mkdir(mode=0o700)
    with sqlite3.connect(path) as c:
        c.executescript(SCHEMA)
        c.execute("INSERT INTO authority VALUES(1,'core-test',0)")
    path.chmod(0o600)
    base=DurableAttemptLedger(path,"core-test",rig.verifier)
    def grant():
        c=rig.claims
        return ClaimGrant(c["task_id"],c["claim_id"],c["agent_id"],c["owner_issuer"],c["owner_subject"],
                          c["projection_generation"],c["exp"]*1000,4)
    base.provision(grant())
    with sqlite3.connect(path) as c:witness=SyntheticWitness(state_root(c))
    ledger=RecoverableWitnessedAttemptLedger(path,"core-test",rig.verifier,
                  witness=witness,witness_key=witness.key.public_key(),capsule_directory=capsules)
    rig.broker.consume_attempt=CoreWitnessedAttemptConsumer(ledger)
    return ledger,witness,grant

def counts(ledger):
    with sqlite3.connect(ledger.path) as c:
        return c.execute("SELECT count(*),sum(consumed_at_ms IS NOT NULL) FROM dispatch_fences").fetchone()

def test_full_broker_uses_shared_authority_and_witness( rig,authority):
    ledger,witness,_=authority
    assert rig.invoke()["model"]=="thinkingmachines/inkling-2-mini"
    assert counts(ledger)==(1,1) and witness.generation==2
    assert not occupied(rig)
    assert rig.invoke(QWEN,round=2)["model"]=="qwen/qwen4-35b-a3b"
    assert counts(ledger)==(2,2) and witness.generation==4
    with sqlite3.connect(ledger.path) as c: assert state_root(c)==witness.root
    assert [x[0] for x in rig.events].count("effect")==2

def test_refreshed_claim_and_model_cannot_respend_round(rig,authority):
    ledger,witness,grant=authority
    rig.invoke()
    rig.claims["claim_id"]="claim2";rig.claims["jti"]="jti2"
    rig.state.update(rig.claims)
    ledger.provision(grant())
    with pytest.raises(AttemptDenied,match="request_already_reserved"):
        rig.invoke(QWEN)
    assert counts(ledger)==(1,1)
    assert [x[0] for x in rig.events].count("effect")==1
    assert not occupied(rig)

def test_lost_witness_ack_never_dispatches_or_replays(rig,authority,tmp_path):
    ledger,witness,_=authority
    witness.mode="lost"
    with pytest.raises(AttemptDenied,match="witness_advance_uncertain"):
        rig.invoke()
    assert not rig.events and not occupied(rig)
    witness.mode=None
    with pytest.raises(AttemptDenied,match="witness_state_mismatch"):
        rig.invoke()
    recovered=ledger.path.parent/"recovered.sqlite"
    assert ledger.export_candidate(recovered)[0]==1
    reopened=RecoverableWitnessedAttemptLedger(recovered,ledger.authority_id,ledger.verifier,
        witness=witness,witness_key=witness.key.public_key(),capsule_directory=ledger._capsules)
    rig.broker.consume_attempt=CoreWitnessedAttemptConsumer(reopened)
    with pytest.raises(AttemptDenied,match="request_already_reserved"):
        rig.invoke()
    assert not rig.events

def test_revoked_or_missing_independent_grant_denies_effect(rig,authority):
    ledger,witness,grant=authority
    ledger.revoke(grant())
    with pytest.raises(AttemptDenied,match="claim_grant_unavailable"):
        rig.invoke()
    assert not rig.events and not occupied(rig)

def test_slot_binding_cannot_be_substituted(authority,rig):
    ledger,witness,_=authority
    original=ledger.consume_dispatch
    def wrong(token,**kwargs):
        dispatch=replace(kwargs["dispatch"],slot_binding_sha256="f"*64)
        return original(token,**(kwargs|{"dispatch":dispatch}))
    ledger.consume_dispatch=wrong
    with pytest.raises(AttemptDenied,match="dispatch_fence_denied"):
        rig.invoke()
    assert not rig.events and not occupied(rig)
    assert counts(ledger)==(1,0) and witness.generation==1

def test_legacy_wire_digest_is_distinct_from_slot_binding():
    d=DispatchBinding("runtime","model","a"*64,"b"*64,"chat_completions")
    assert d.digest!=replace(d,slot_binding_sha256="c"*64).digest
    with pytest.raises(AttemptDenied):replace(d,slot_binding_sha256="invalid").digest

from assistx.core_endpoint_harnesses import CORE_HARNESSES

@pytest.mark.parametrize("rig",[(a,) for a in CORE_HARNESSES],indirect=True)
def test_all_five_endpoints_consume_witnessed_slot_bound_attempt(rig,authority):
    ledger,witness,_=authority
    alias=rig.claims["allowed_model_aliases"][0]
    assert rig.invoke(alias,max_tokens=min(512,CORE_HARNESSES[alias].output_ceiling))["model"]==CORE_HARNESSES[alias].provider_model
    assert counts(ledger)==(1,1) and witness.generation==2
    assert [e[0] for e in rig.events]==["effect","persist","verify"]
    assert not occupied(rig)
