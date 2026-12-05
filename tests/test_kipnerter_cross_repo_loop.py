"""Cross-repository composition test, opt-in with an exact Auto-Router checkout.

ASGI transport, real signed credential and recoverable SQLite ledger.
Synthetic resource-owner callback and witness: NOT physical dispatch evidence.
"""
import hashlib
import json
import os
import sqlite3
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from assistx import executor_claims, fleet_supply_effect_gate
from assistx.inference_bound_broker import build_bound_attempt_broker
from assistx.inference_attempt_ledger import DispatchBinding
from assistx.model_specific_agent_loop import Binding
from assistx.model_specific_claim_runner import ClaimedModel,run_claimed_model_loop
from test_inference_attempt_recovery import recoverable
from test_inference_attempt_witness import anchored
from test_inference_dispatch_fence import lab

RESERVE="synthetic-reserve-credential-for-tests"
CONSUME="synthetic-consume-credential-for-tests"


@pytest.mark.skipif(os.getenv("KIPNERTER_CROSS_REPO_LOOP_TEST")!="1",
                    reason="requires exact Auto-Router review checkout")
@pytest.mark.parametrize("mode",["success","revoked_after_consume","terminal_unverified","changed_bytes","pause_before_consume","pause_after_consume"])
def test_claim_runner_actual_router_and_witnessed_broker(lab,recoverable,monkeypatch,mode):
    from auto_router.bound_attempt_broker import BoundAttemptClient,PreparedProviderRequest
    from auto_router.bound_loop_gateway import BoundLoopGateway,LoopTarget,OwnerTerminal
    ledger,_,grant,_,witness,_=recoverable
    _,signer,claims,_,_=lab
    claims.update(aud=["assistx-executor","auto-router"],scopes=["inference","context","complete"],
                  allowed_tools=["knowledge.read"],max_input_tokens=4096,max_output_tokens=1024)
    token=signer.encode(claims)
    state=dict(active=True,status="RUNNING",task_id=grant.task_id,claim_id=grant.claim_id,agent_id=grant.agent_id,
               owner_issuer=grant.owner_issuer,owner_subject=grant.owner_subject,
               projection_generation=grant.projection_generation,lease_expires_at_ts=grant.expires_at_ms,
               projection_expires_at_ts=grant.expires_at_ms)
    def read(task_id):
        assert task_id==grant.task_id
        return dict(state)
    monkeypatch.setattr(executor_claims,"read_claim_state",lambda _factory,task_id:read(task_id))
    monkeypatch.setattr(fleet_supply_effect_gate,"current_supply_permits_effect",
                        lambda *_:SimpleNamespace(allowed=True))
    app=FastAPI()
    app.include_router(build_bound_attempt_broker(ledger,read,reserve_token=RESERVE,consume_token=CONSUME))
    def client(role,secret):
        return BoundAttemptClient(endpoint="https://synthetic.invalid/api/executor/attempts/v2/"+role,
               role=role,service_token=secret,transport=httpx.ASGITransport(app=app))
    reserve=client("reserve",RESERVE)
    consume=client("consume",CONSUME)
    target=LoopTarget("synthetic-handle","local/model","runtime-1","model.gguf","a"*64,8192)
    owner_calls=[]
    decisions=iter([{"tool":"knowledge.read","query":"synthetic query"},{"answer":"synthetic answer"}])
    async def owner(executor_token,selected,prepared,reserved,deadline):
        assert selected==target and executor_token==token
        assert prepared.binding.digest==DispatchBinding(
            prepared.binding.runtime_id,prepared.binding.provider_model,
            prepared.binding.artifact_sha256,prepared.binding.payload_sha256,prepared.binding.route).digest
        owner_calls.append(reserved.request_id)
        if mode=="changed_bytes":
            payload=json.loads(prepared.body)
            payload["messages"][1]["content"]="changed"
            prepared=PreparedProviderRequest.prepare(runtime_id=target.runtime_id,
                provider_model=target.provider_model,artifact_sha256=target.artifact_sha256,
                route="chat_completions",payload=payload)
        if mode=="pause_before_consume":
            state["status"]="PAUSING"
        consumed=await consume.submit(executor_token=executor_token,request_id=reserved.request_id,
                        model=target.router_alias,input_tokens=100,output_tokens=1024,prepared=prepared)
        assert consumed.attempt==reserved.attempt and consumed.dispatch_authorized is False
        if mode=="revoked_after_consume":
            state["active"]=False
        if mode=="pause_after_consume":
            state["status"]="PAUSING"
        body=json.dumps({"model":target.provider_model,"choices":[{"finish_reason":"stop","message":
                   {"role":"assistant","content":json.dumps(next(decisions))}}],
                   "usage":{"prompt_tokens":100,"completion_tokens":5,"total_tokens":105}}).encode()
        return OwnerTerminal(consumed,body,hashlib.sha256(body).hexdigest())
    gateway=BoundLoopGateway(target=target,reservation_client=reserve,
        authorize=lambda *_:state["active"],count_tokens=lambda *_:100,owner_dispatch=owner,
        verify_terminal=lambda _,_p,_r,t:mode!="terminal_unverified" and
                    t.attestation==hashlib.sha256(t.response_bytes).hexdigest())
    events=[]
    runs=set()
    def journal(identity):
        if identity["correlation_id"] in runs: raise RuntimeError("already reserved")
        runs.add(identity["correlation_id"])
        return events.append
    args=dict(token=token,model=ClaimedModel(Binding(target.model_handle,"lfm3"),
        target.router_alias,target.provider_model,4096),request="synthetic private request",
        task_id=grant.task_id,claim_id=grant.claim_id,agent_id=grant.agent_id,
        projection=SimpleNamespace(generation=grant.projection_generation),
        neo_factory=lambda:SimpleNamespace(close=lambda:None),broker=gateway,
        evidence_reader=lambda *_:"synthetic private evidence",count_tokens=lambda *_:100,
        journal_factory=journal,codec=ledger.verifier)
    result=run_claimed_model_loop(**args)
    with sqlite3.connect(ledger.path) as conn:
        spent=conn.execute("SELECT spent FROM grants").fetchone()[0]
        consumed_count=conn.execute("SELECT count(*) FROM dispatch_fences WHERE consumed_at_ms IS NOT NULL").fetchone()[0]
    if mode=="success":
        assert result.status=="completed" and result.text=="synthetic answer"
        assert (spent,consumed_count,witness.generation)==(2,2,4)
        assert len(set(owner_calls))==2 and sum(e.get("total_tokens",0) for e in events)==210
        with pytest.raises(RuntimeError):
            run_claimed_model_loop(**args)
    else:
        assert result.status==("denied" if mode=="pause_after_consume" else "unconfirmed") and not result.text
        assert (spent,consumed_count,witness.generation)==(1,0,1) if mode in ("changed_bytes","pause_before_consume") else (spent,consumed_count,witness.generation)==(1,1,2)
        assert len(owner_calls)==1
    assert "synthetic private" not in str(events)
    print(mode, "spent",spent,"consumed",consumed_count,"witness generation",witness.generation)
