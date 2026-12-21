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
    from assistx.core_physical_completion import PhysicalCompletion,validate_completion
    assert type(result) is PhysicalCompletion
    payload,evidence=validate_completion(result,ep,cid,1)
    assert payload["model"]==ep.policy.provider_model
    assert evidence["source"]=="witnessed_physical_completion"
    assert len(evidence["physical_execution_id"])==32
    assert "router_request_id" not in evidence
    assert evidence["witness_generation"]==terminal_store.witness.generation
    assert evidence["hardware_attested"] is False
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

def test_explicit_startup_binding_passes_exact_reviewed_composition(rig,http_native,terminal_store,monkeypatch):
    from fastapi import FastAPI
    from assistx.core_startup import bind_core_executor, seal_core_executor, start_bound_executor, CoreStartupHold
    dispatch,_=compose(rig,http_native,terminal_store,monkeypatch)
    app=FastAPI()
    bind_core_executor(app,dispatch)
    with pytest.raises(CoreStartupHold):
        bind_core_executor(app,dispatch)
    assert seal_core_executor(app) is dispatch
    calls=[]
    start_bound_executor(dispatch,lambda **kw:calls.append(kw))
    assert calls==[{"core_dispatch":dispatch}]
    with pytest.raises(CoreStartupHold):
        seal_core_executor(app)
    assert not http_native.requests and terminal_store.witness.generation==0

def test_startup_hold_never_falls_back(rig,http_native,terminal_store,monkeypatch):
    from fastapi import FastAPI
    from assistx.core_startup import bind_core_executor, seal_core_executor, start_bound_executor, CoreStartupHold
    dispatch,_=compose(rig,http_native,terminal_store,monkeypatch)
    for bad in (replace(dispatch,preflight=None),replace(dispatch,broker=lambda *_:None),
                replace(dispatch,codec=rig.signer),replace(dispatch,require_physical_completion=False)):
        with pytest.raises(CoreStartupHold):
            bind_core_executor(FastAPI(),bad)
    app=FastAPI()
    bind_core_executor(app,dispatch)
    sealed=seal_core_executor(app)
    calls=[]
    def fail(**kw):
        calls.append(kw)
        raise OSError("private diagnostic")
    with pytest.raises(CoreStartupHold,match="configured core executor startup failed"):
        start_bound_executor(sealed,fail)
    assert calls==[{"core_dispatch":dispatch}]
    monkeypatch.setenv("ASSISTX_FLEET_EXECUTOR_ENABLED","false")
    with pytest.raises(CoreStartupHold):
        start_bound_executor(dispatch,executor_module._start_executor_loop)
    monkeypatch.setenv("ASSISTX_FLEET_EXECUTOR_ENABLED","true")
    monkeypatch.setattr(executor_module,"_executor_started",True)
    with pytest.raises(CoreStartupHold):
        start_bound_executor(dispatch,executor_module._start_executor_loop)
    assert not http_native.requests and terminal_store.witness.generation==0

def test_unbound_startup_preserves_legacy_and_rejects_late_binding(rig,http_native,terminal_store,monkeypatch):
    from fastapi import FastAPI
    from assistx.core_startup import bind_core_executor, seal_core_executor, start_bound_executor, CoreStartupHold
    dispatch,_=compose(rig,http_native,terminal_store,monkeypatch)
    app=FastAPI()
    assert seal_core_executor(app) is None
    calls=[]
    start_bound_executor(None,lambda **kw:calls.append(kw))
    assert calls==[{}]
    assert seal_core_executor(app) is None
    with pytest.raises(CoreStartupHold):
        bind_core_executor(app,dispatch)
    bad=FastAPI()
    bad.state._assistx_core_startup_binding=None
    with pytest.raises(CoreStartupHold):
        seal_core_executor(bad)
    assert not http_native.requests and terminal_store.witness.generation==0

def test_mutated_terminal_wiring_refused_at_lifespan(rig,http_native,terminal_store,monkeypatch):
    from fastapi import FastAPI
    from assistx.core_startup import bind_core_executor, seal_core_executor, CoreStartupHold
    dispatch,_=compose(rig,http_native,terminal_store,monkeypatch)
    app=FastAPI()
    bind_core_executor(app,dispatch)
    dispatch.broker.verify_terminal=lambda *_:True
    with pytest.raises(CoreStartupHold,match="shared witnessed terminal store required"):
        seal_core_executor(app)
    assert not http_native.requests and terminal_store.witness.generation==0

def test_real_api_lifespan_routes_bound_startup_and_refuses_failure(rig,http_native,terminal_store,monkeypatch):
    import asyncio
    from fastapi import FastAPI
    from assistx import api, paperclip_poller, intent_orchestrator, maintenance, model_prober, kg_harvester, repo_task_generator
    from assistx.llm import client as llm_client
    from assistx.core_startup import bind_core_executor
    dispatch,_=compose(rig,http_native,terminal_store,monkeypatch)
    def noop(*args,**kwargs):
        pass
    monkeypatch.setattr(api,"validate_runtime_configuration",noop)
    monkeypatch.setattr(api,"Neo4jClient",lambda:SimpleNamespace(ensure_schema=noop,close=noop))
    for module,name in (
        (paperclip_poller,"schedule_paperclip_poller"),(intent_orchestrator,"schedule_intent_orchestrator"),
        (maintenance,"schedule_maintenance_job"),(model_prober,"schedule_prober"),
        (maintenance,"run_stale_claim_reaper_loop"),(api,"start_recovery_reconciler"),
        (api,"start_execution_reconciler"),(kg_harvester,"_start_harvester_loop"),
        (repo_task_generator,"start_repo_task_generator"),(llm_client,"start_fleet_loader"),
    ):
        monkeypatch.setattr(module,name,noop)
    calls=[]
    def start(**kw):
        calls.append(kw)
    monkeypatch.setattr(executor_module,"_start_executor_loop",start)
    async def enter(app):
        async with api.lifespan(app):
            return True
    legacy=FastAPI()
    assert asyncio.run(enter(legacy))
    bound=FastAPI()
    bind_core_executor(bound,dispatch)
    assert asyncio.run(enter(bound))
    assert calls==[{},{"core_dispatch":dispatch}]
    def fail(**kw):
        calls.append(kw)
        raise RuntimeError("private failure")
    monkeypatch.setattr(executor_module,"_start_executor_loop",fail)
    failed=FastAPI()
    bind_core_executor(failed,dispatch)
    with pytest.raises(RuntimeError,match="configured core executor startup failed"):
        asyncio.run(enter(failed))
    assert calls==[{},{"core_dispatch":dispatch},{"core_dispatch":dispatch}]
    assert not http_native.requests and terminal_store.witness.generation==0


@pytest.mark.parametrize("rig", [("local/qwen4-35b-a3b-strata-compact",),
                                  ("local/xwing-qwen4-35b-a3b-strata-compact",)], indirect=True)
def test_deployment_bootstrap_strata_binding(rig,http_native,terminal_store,monkeypatch):
    from fastapi import FastAPI
    from assistx.core_deployment_bootstrap import bootstrap_core_application
    from assistx.core_startup import seal_core_executor
    _, kwargs = compose(rig,http_native,terminal_store,monkeypatch)
    alias = rig.claims["allowed_model_aliases"][0]
    app = FastAPI()
    assert bootstrap_core_application(app, required_aliases=[alias], **kwargs) is app
    assert seal_core_executor(app).preflight(alias,rig.projection)
    assert not http_native.requests and terminal_store.witness.generation == 0


def test_deployment_bootstrap_missing_target_holds(rig,http_native,terminal_store,monkeypatch):
    from fastapi import FastAPI
    from assistx.core_deployment_bootstrap import bootstrap_core_application
    from assistx.core_startup import CoreStartupHold
    _, kwargs = compose(rig,http_native,terminal_store,monkeypatch)
    alias = rig.claims["allowed_model_aliases"][0]
    other = next(a for a in CORE_HARNESSES if a != alias)
    app = FastAPI()
    with pytest.raises(CoreStartupHold,match="bootstrap held"):
        bootstrap_core_application(app, required_aliases=[alias,other], **kwargs)
    assert not hasattr(app.state,"_assistx_core_startup_binding")
    assert not http_native.requests and terminal_store.witness.generation == 0


def test_deployment_bootstrap_projection_change_holds(rig,http_native,terminal_store,monkeypatch):
    from fastapi import FastAPI
    from assistx.core_deployment_bootstrap import bootstrap_core_application
    from assistx.core_startup import CoreStartupHold
    _, kwargs = compose(rig,http_native,terminal_store,monkeypatch)
    alias = rig.claims["allowed_model_aliases"][0]
    p=rig.projection
    changed=SimpleNamespace(generation=p.generation+1,expires_at_ms=p.expires_at_ms,
                            providers=p.providers)
    calls=[]
    def loader():
        calls.append(True)
        return p if len(calls)<=2 else changed
    kwargs["projection_loader"]=loader
    app=FastAPI()
    with pytest.raises(CoreStartupHold,match="bootstrap held"):
        bootstrap_core_application(app,required_aliases=[alias],**kwargs)
    assert len(calls)==3
    assert not hasattr(app.state,"_assistx_core_startup_binding")
    assert not http_native.requests and terminal_store.witness.generation==0


@pytest.mark.parametrize("aliases", [[], ["unknown"], ["local/inkling-2-mini"]*2, [True]])
def test_deployment_bootstrap_invalid_targets_before_composition(aliases,monkeypatch):
    from fastapi import FastAPI
    from assistx import core_deployment_bootstrap as bootstrap
    from assistx.core_startup import CoreStartupHold
    monkeypatch.setattr(bootstrap,"compose_core_dispatch",
                        lambda **kw:pytest.fail("invalid selection composed"))
    with pytest.raises(CoreStartupHold,match="invalid required"):
        bootstrap.bootstrap_core_application(FastAPI(),required_aliases=aliases)



def test_recovery_composition_reuses_pinned_owner_and_shared_ledger(rig,http_native,terminal_store,monkeypatch):
    import json,time
    from assistx.core_native_transport import canonical,_SLOT_RECONCILIATION_DOMAIN
    from assistx.inference_attempt_ledger import AttemptDenied
    from test_core_graph_delivery import Tx,neo_for,case
    t=terminal_store;rig.invoke();a,_,n,_=t.records[0]
    p=rig.projection;p.revision='fixture-revision';p.total_slots=1
    _,_,state=case();state.update(claim_id=a.claim_id,agent_id=a.agent_id,
        owner_issuer=rig.claims['owner_issuer'],owner_subject=rig.claims['owner_subject'],
        task_expiry=rig.claims['exp']*1000+1000,retry_hold=False)
    _,kwargs=compose(rig,http_native,t,monkeypatch)
    opened=[];closed=[];transactions=[];attested=[]
    def graph():
        tx=Tx(state);transactions.append(tx);neo=neo_for(tx);neo.close=lambda:closed.append(True);opened.append(True);return neo
    def no_issue(*_):pytest.fail('recovery must not issue a claim')
    dispatch=mod.compose_core_dispatch(**{**kwargs,'neo_factory':graph,'existing_claim_token':no_issue})
    def release(pin,body,deadline):
        assert pin==http_native.pins[a.alias] and time.monotonic()<deadline
        attested.append(body);return body,http_native.owner.sign(_SLOT_RECONCILIATION_DOMAIN+canonical(body))
    def answer(a,n,c):return c['answer']=='qualified synthetic result'
    with pytest.raises(CoreBrokerHold):mod.compose_core_recovery(dispatch,validate_answer=None,attest_release=release)
    with pytest.raises(CoreBrokerHold):mod.compose_core_recovery(dispatch,validate_answer=answer,attest_release=None)
    recover=mod.compose_core_recovery(dispatch,validate_answer=answer,attest_release=release)
    token=rig.signer.encode(rig.claims);before=t.authority.path.read_bytes();slots=rig.path.read_bytes();generation=t.witness.generation
    args=dict(attempt=a,terminal=n,token=token)
    assert recover(**args)['status']=='DONE'
    assert len(http_native.requests)==1 and len(attested)==1 and len(transactions)==1
    assert transactions[0].commits==1 and json.loads(transactions[0].calls[-1][1]['result_json'])['recovered_response'] is True
    assert t.authority.path.read_bytes()==before and rig.path.read_bytes()==slots and t.witness.generation==generation
    denied=mod.compose_core_recovery(dispatch,validate_answer=answer,attest_release=lambda *_:({},b'0'*64))
    with pytest.raises(AttemptDenied):denied(**args)
    assert transactions[-1].calls==[] and transactions[-1].commits==0
    old=http_native.transport.pins.pop(a.alias)
    try:
        with pytest.raises(AttemptDenied):recover(**args)
    finally:http_native.transport.pins[a.alias]=old
    assert len(opened)==len(closed)==2 and len(http_native.requests)==1
