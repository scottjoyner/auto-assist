"""Owner coordinator qualification with real signed claim, ledger and local witness.

Native terminal transport and independent resource custody are test doubles.
No model endpoint, production key or TPM state is accessed.
"""
from dataclasses import replace
import hashlib
import json
import sqlite3
import time
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from assistx.bound_loop_owner_attempt import execute_owner_attempt,NativeTerminal,OwnerAttemptHold
from assistx.exact_loop_checkpoint import ExactLoopCheckpoint
from assistx.heavy_agent_graph_witness import SQLiteWitnessAuthority,WitnessBinding
from assistx.inference_attempt_ledger import DispatchBinding
from assistx.mobile_physical_lease_check import binding_from_lease
from test_mobile_physical_execution import host,terminal_for,TARGET
from test_inference_attempt_recovery import recoverable
from test_inference_attempt_witness import anchored
from test_inference_dispatch_fence import lab


@pytest.mark.parametrize("mode",["success","wrong_consumption","revoked_before_intent",
    "native_unconfirmed","wrong_slot","wrong_response_model","witness_failure","revoked_after_effect"])
def test_owner_attempt_composition(host,lab,recoverable,tmp_path,mode):
    ledger,_,grant,_,attempt_witness,_=recoverable
    _,signer,claims,_,_=lab
    claims.update(aud=["assistx-executor","auto-router"])
    token=signer.encode(claims)
    slot_ledger,initial,markers=host
    slot_ledger.release(initial)
    lease=slot_ledger.acquire(grant.task_id,grant.claim_id,duration_ms=25000)
    request=json.dumps(dict(model="fixture-model",messages=[
        dict(role="system",content="instruction"),dict(role="user",content="synthetic")],
        stream=False,temperature=0.1,max_tokens=10),separators=(",",":")).encode()
    dispatch=DispatchBinding(TARGET.runtime_id,"fixture-model",TARGET.artifact_fingerprint[7:],
                            hashlib.sha256(request).hexdigest(),"chat_completions")
    request_id="loop:"+"a"*64
    alias="local/model"
    attempt=ledger.reserve(token,request_id=request_id,model=alias,
                           input_tokens=10,output_tokens=10,dispatch=dispatch)
    reserved=dict(request_id=request_id,attempt=attempt,binding_sha256=dispatch.digest,
                  status="reserved",dispatch_authorized=False)
    witness=SQLiteWitnessAuthority.provision(tmp_path/"owner-witness")
    scope=WitnessBinding("owner-attempt-test",1,witness.public_key,witness)
    root=tmp_path/"owner-checkpoint";root.mkdir(mode=0o700)
    cp=ExactLoopCheckpoint(root,witness=scope,dispatch=dispatch,request_id=request_id,attempt=attempt,
         target=TARGET,binding=binding_from_lease(lease),execution_id="c"*32)
    witness.register_scope(scope.checkpoint_id,scope.epoch,cp.identity_sha256)
    state=dict(active=True,status="RUNNING",kind="development",
               task_id=grant.task_id,claim_id=grant.claim_id,agent_id=grant.agent_id,
               owner_issuer=grant.owner_issuer,owner_subject=grant.owner_subject,
               projection_generation=grant.projection_generation,
               lease_expires_at_ts=grant.expires_at_ms,projection_expires_at_ts=grant.expires_at_ms)
    calls=[]
    def consume(tok,rid,model,i,o,d):
        calls.append("consume")
        n=ledger.consume_dispatch(tok,request_id=rid,model=model,input_tokens=i,output_tokens=o,dispatch=d)
        if mode=="revoked_before_intent":state["active"]=False
        return {**reserved,"status":"consumed","attempt":n+int(mode=="wrong_consumption")}
    def invoke(target,raw,effect,deadline,cancel):
        calls.append("invoke")
        assert raw==request and effect.check_lock(effect.lease,target,effect.identity)
        assert cp.witness.read(cp.identity_sha256)["sequence"]==1
        if mode=="native_unconfirmed":raise TimeoutError()
        response=json.dumps(dict(model="other" if mode=="wrong_response_model" else "fixture-model",
            choices=[dict(finish_reason="stop",message=dict(role="assistant",content="synthetic"))])).encode()
        obs=terminal_for(effect,response)
        if mode=="wrong_slot":obs=replace(obs,slot=1)
        if mode=="witness_failure":
            def offline(*_):raise OSError("synthetic witness failure")
            witness.compare_and_advance=offline
        if mode=="revoked_after_effect":state["active"]=False
        return NativeTerminal(obs,response)
    args=dict(token=token,alias=alias,reserved=reserved,request_bytes=request,
        deadline=time.monotonic()+30,verifier=ledger.verifier,read_claim=lambda _:dict(state),
        count_tokens=lambda *_:10,consume=consume,ledger=slot_ledger,lease=lease,
        checkpoint=cp,marker_directory=markers,owner_check=lambda *_:True,
        native_invoke=invoke,cancel_upstream=lambda _:calls.append("cancel"),
        authority_id="fixture-owner",authority_generation=1,owner_key=Ed25519PrivateKey.generate())
    if mode=="success":
        result=execute_owner_attempt(**args)
        assert result.consumed["status"]=="consumed"
        assert slot_ledger.free_slots()==(0,)
        assert cp.witness.read(cp.identity_sha256)["sequence"]==2
        assert calls==["consume","invoke"]
        assert json.loads(result.attestation.document)["response_sha256"]==hashlib.sha256(result.response_bytes).hexdigest()
        with pytest.raises(OwnerAttemptHold):execute_owner_attempt(**args)
        assert calls==["consume","invoke"]
    else:
        with pytest.raises(OwnerAttemptHold):execute_owner_attempt(**args)
        if mode=="wrong_consumption":
            assert calls==["consume"] and slot_ledger.free_slots()==(0,)
        elif mode=="revoked_before_intent":
            assert calls==["consume"] and slot_ledger.free_slots()==()
        else:
            assert calls==["consume","invoke","cancel"]
            assert slot_ledger.free_slots()==()
            assert list(markers.glob("*.inflight"))
    assert attempt_witness.generation==2
    with sqlite3.connect(ledger.path) as db:
        assert db.execute("SELECT count(*) FROM dispatch_fences WHERE consumed_at_ms IS NOT NULL").fetchone()==(1,)
