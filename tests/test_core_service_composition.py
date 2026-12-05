from types import SimpleNamespace
from dataclasses import replace
import threading
import pytest
from assistx import core_service_composition as mod
from assistx.core_endpoint_harnesses import CORE_HARNESSES,resolve_projected_endpoint
from assistx.core_physical_broker import CoreBrokerHold
from assistx.model_specific_agent_loop import Binding
from test_core_physical_broker import rig,occupied
from test_core_native_transport import http_native
from test_core_witnessed_terminal import terminal_store
from test_safe_fleet_executor import SharedState,FakeFactory
from assistx import fleet_executor as executor_module

def compose(rig,http_native,terminal_store,monkeypatch):
    monkeypatch.setattr(mod,"read_claim_state",lambda *_:rig.state)
    def issuer(task,claim,agent,alias,generation):
        return rig.signer.encode({**rig.claims,"allowed_model_aliases":[alias]})
    kwargs=dict(authority=terminal_store.authority,terminal_store=terminal_store.store,
                transport=http_native.transport,resources=rig.broker.resources,
                neo_factory=rig.broker.neo_factory,projection_loader=lambda:rig.projection,
                existing_claim_token=issuer,resource_guard=lambda *_:True,
                owner_check=lambda *_:True,count_tokens=lambda *_:100,
                evidence_reader=lambda *_:pytest.fail("unexpected evidence read"),
                cancel_upstream=lambda *_:None,journal_factory=lambda _:lambda e:None)
    return mod.compose_core_dispatch(**kwargs),kwargs

@pytest.mark.parametrize("rig",[(a,) for a in CORE_HARNESSES],indirect=True)
def test_composed_real_http_witnessed_terminal(rig,http_native,terminal_store,monkeypatch):
    dispatch,_=compose(rig,http_native,terminal_store,monkeypatch)
    a=rig.claims["allowed_model_aliases"][0]
    assert dispatch.preflight(a,rig.projection)
    assert dispatch.count_tokens(Binding("physical-handle",CORE_HARNESSES[a].profile),[])==100
    token=dispatch.issue_existing_claim_token("task1","claim1","agent1",a)
    ep=resolve_projected_endpoint(rig.projection,a)
    from assistx.model_specific_claim_runner import ClaimedModel
    import hashlib,json
    cid="agentloop:"+hashlib.sha256(json.dumps(["task1","claim1","agent1",7],separators=(",",":")).encode()).hexdigest()
    model=ClaimedModel(Binding(ep.model_instance_id,ep.policy.profile),a,ep.policy.provider_model,ep.policy.input_ceiling,ep)
    result=dispatch.broker(token,model,{"model":ep.policy.provider_model,"messages":[{"role":"user","content":"review"}],"max_tokens":min(512,ep.policy.output_ceiling),"stream":False},10,cid,1)
    assert result["model"]==ep.policy.provider_model
    assert terminal_store.witness.generation==3
    assert not occupied(rig) and len(http_native.requests)==1

def test_preflight_hold_without_claim(rig,http_native,terminal_store,monkeypatch):
    dispatch,_=compose(rig,http_native,terminal_store,monkeypatch)
    a=rig.claims["allowed_model_aliases"][0]
    http_native.transport.pins.clear()
    p=rig.projection;doc={"generation":p.generation,"revision":"core","expires_at_ms":p.expires_at_ms,"providers":p.providers}
    tasks=[{"id":"task1","priority":"interactive","payload":{"model":a,"prompt":"review"}}]
    state=SharedState(tasks,capacity=1)
    e=executor_module.FleetExecutor(neo_factory=FakeFactory(state),projection_loader=lambda:doc,core_dispatch=dispatch)
    e._list_ready_llm_tasks=lambda *_:tasks
    try:
        assert e.run_once()["claimed"]==0 and not state.claimed
        assert not http_native.requests
    finally:e.stop()

def test_independent_keys_and_exact_claim_scope(rig,http_native,terminal_store,monkeypatch):
    dispatch,kwargs=compose(rig,http_native,terminal_store,monkeypatch)
    http_native.transport.owner_key=rig.verifier.public_key
    with pytest.raises(CoreBrokerHold,match="keys must differ"):
        mod.compose_core_dispatch(**kwargs)
    with pytest.raises(CoreBrokerHold,match="scope mismatch"):
        dispatch.issue_existing_claim_token("task1","wrong","agent1",rig.claims["allowed_model_aliases"][0])

def test_missing_tokenizer_never_calls_serving_counter(rig,http_native,terminal_store,monkeypatch):
    _,kwargs=compose(rig,http_native,terminal_store,monkeypatch)
    kwargs["count_tokens"]=lambda *_:pytest.fail("unbound tokenizer invoked")
    dispatch=mod.compose_core_dispatch(**kwargs)
    a=rig.claims["allowed_model_aliases"][0]
    with pytest.raises(CoreBrokerHold,match="ambiguous serving tokenizer"):
        dispatch.count_tokens(Binding("missing-handle",CORE_HARNESSES[a].profile),[])
    assert not http_native.requests
