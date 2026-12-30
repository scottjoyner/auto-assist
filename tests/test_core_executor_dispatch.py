import json
import threading
import time
from assistx import fleet_executor as module
from assistx.core_endpoint_harnesses import CORE_HARNESSES
from assistx.core_executor_dispatch import CoreExecutorDispatch
from test_safe_fleet_executor import SharedState, FakeFactory, wait_until_idle
from test_core_endpoint_harnesses import projected
from test_model_specific_claim_runner import fixture
import pytest

@pytest.mark.parametrize("alias",CORE_HARNESSES)
def test_continuous_executor_core_dispatch(monkeypatch,alias):
    h=CORE_HARNESSES[alias]
    p=projected(alias)
    doc={"generation":p.generation,"revision":"core","expires_at_ms":p.expires_at_ms,
         "providers":p.providers}
    tasks=[{"id":"task1","priority":"interactive","required_capabilities":["llm"],
            "payload":{"model":alias,"prompt":"Review evidence"}}]
    state=SharedState(tasks,capacity=1)
    args,claims,active,events,calls,tools=fixture(monkeypatch)
    claims.update(claim_id="claim-task1",agent_id=module.EXECUTOR_AGENT_ID,
                  allowed_model_aliases=[alias])
    def broker(token,model,payload,timeout,cid,index):
        calls.append(model)
        assert model.router_alias==alias
        assert model.projected_endpoint.model_instance_id=="physical-handle"
        return {"model":h.provider_model,"choices":[{"finish_reason":"stop","message":{"role":"assistant","content":'{"answer":"Completed reviewed work"}'}}]}
    dispatch=CoreExecutorDispatch(lambda *a:"fixture-token",broker,args["evidence_reader"],
                                  args["count_tokens"],args["journal_factory"],args["codec"])
    executor=module.FleetExecutor(neo_factory=FakeFactory(state),projection_loader=lambda:doc,
                                 router_runner=lambda *_:pytest.fail("legacy fallback"),core_dispatch=dispatch)
    executor._list_ready_llm_tasks=lambda *_:tasks
    try:
        assert executor.run_once()["claimed"]==1
        wait_until_idle(executor)
        assert len(calls)==1 and len(state.completed)==1
        result=state.completed[0]["result"]
        assert result["provider_model"]==h.provider_model
        assert result["execution_path"]=="claim_bound_core_harness"
        assert len(result["content_sha256"])==64
    finally:
        executor.stop()

def test_missing_core_dispatch_holds_before_claim():
    alias="local/inkling-2-mini";p=projected(alias)
    doc={"generation":p.generation,"revision":"core","expires_at_ms":p.expires_at_ms,"providers":p.providers}
    tasks=[{"id":"task1","priority":"interactive","payload":{"model":alias,"prompt":"Review evidence"}}]
    state=SharedState(tasks,capacity=1)
    executor=module.FleetExecutor(neo_factory=FakeFactory(state),projection_loader=lambda:doc,
                                 router_runner=lambda *_:pytest.fail("legacy fallback"))
    executor._list_ready_llm_tasks=lambda *_:tasks
    try:
        assert executor.run_once()["claimed"]==0
        assert not state.claimed and not state.completed
    finally:
        executor.stop()

def test_ambiguous_core_effect_never_commits_or_falls_back(monkeypatch):
    alias="local/inkling-2-mini";p=projected(alias)
    doc={"generation":p.generation,"revision":"core","expires_at_ms":p.expires_at_ms,"providers":p.providers}
    tasks=[{"id":"task1","priority":"interactive","payload":{"model":alias,"prompt":"Review evidence"}}]
    state=SharedState(tasks,capacity=1)
    args,claims,active,events,calls,tools=fixture(monkeypatch)
    claims.update(claim_id="claim-task1",agent_id=module.EXECUTOR_AGENT_ID,allowed_model_aliases=[alias])
    def broker(*a):
        calls.append(1)
        raise TimeoutError("ambiguous effect")
    dispatch=CoreExecutorDispatch(lambda *a:"fixture-token",broker,args["evidence_reader"],args["count_tokens"],args["journal_factory"],args["codec"])
    executor=module.FleetExecutor(neo_factory=FakeFactory(state),projection_loader=lambda:doc,
                                  router_runner=lambda *_:pytest.fail("legacy fallback"),core_dispatch=dispatch)
    executor._list_ready_llm_tasks=lambda *_:tasks
    try:
        assert executor.run_once()["claimed"]==1
        wait_until_idle(executor)
        assert calls==[1] and not state.completed
    finally:
        executor.stop()

def test_task_family_plans_authorized_work_and_holds_busy_group(monkeypatch):
    p=projected(*CORE_HARNESSES)
    doc={"generation":p.generation,"revision":"core","expires_at_ms":p.expires_at_ms,"providers":p.providers}
    inventory=module.ProjectionInventory.from_document(doc)
    executor=module.FleetExecutor(projection_loader=lambda:doc)
    try:
        inkling="local/inkling-2-mini";ornith="local/xwing-inkling-2-mini"
        payload={"core_task_family":"engineering","allowed_model_aliases":[inkling,ornith]}
        assert executor._select_task_alias(payload,inventory)==inkling
        executor._pick_count[inkling]=2
        assert executor._select_task_alias(payload,inventory)==ornith
        executor._active["other"]={"resource_group":"x1-370-shared"}
        assert executor._select_task_alias(payload,inventory)==ornith
        assert executor._select_task_alias(payload,inventory,pinned=inkling)==inkling
        with pytest.raises(module.RuntimeProjectionBlocked):
            executor._select_task_alias({**payload,"model":inkling},inventory)
        with pytest.raises(module.RuntimeProjectionBlocked):
            executor._select_task_alias({"core_task_family":"reasoning","allowed_model_aliases":[inkling],
                                         "model":"local/qwen4-35b-a3b"},inventory)
    finally:
        executor.stop()


def test_retired_xwing_alias_does_not_reenter_legacy_path():
    p=projected("local/xwing-inkling-2-mini")
    d={"generation":p.generation,"revision":"core","expires_at_ms":p.expires_at_ms,"providers":p.providers}
    inventory=module.ProjectionInventory.from_document(d)
    e=module.FleetExecutor(projection_loader=lambda:d)
    try:
        with pytest.raises(module.RuntimeProjectionBlocked,match="retired core alias"):
            e._select_task_alias({"model":"local/ornith-1.5-35b"},inventory)
    finally:e.stop()

@pytest.mark.parametrize("fault",["runtime","artifact","revision","generation","digest","model","loader"])
def test_fresh_delivery_fence_withholds_core_completion(fault):
    import copy
    import hashlib
    alias="local/inkling-2-mini";p=projected(alias)
    doc={"generation":p.generation,"revision":"core","expires_at_ms":p.expires_at_ms,"providers":p.providers}
    current=copy.deepcopy(doc)
    tasks=[{"id":"task1","priority":"interactive","payload":{"model":alias,"prompt":"Review"}}]
    state=SharedState(tasks,capacity=1)
    ep=module.resolve_projected_endpoint(p,alias)
    called=[]
    def run(**kwargs):
        called.append(True)
        text="Reviewed work"
        r={"model":alias,"provider_model":ep.policy.provider_model,"node_id":ep.policy.node_id,
           "runtime_instance_id":ep.runtime_id,"model_instance_id":ep.model_instance_id,
           "artifact_fingerprint":ep.artifact_fingerprint,"execution_path":"claim_bound_core_harness",
           "content":text,"content_sha256":hashlib.sha256(text.encode()).hexdigest(),"exit_code":0,"harness_rounds":1}
        if fault=="runtime":current["providers"][0]["runtime_instance_id"]="new-runtime"
        if fault=="artifact":current["providers"][0]["models"][0]["artifact_fingerprint"]="sha256:"+"b"*64
        if fault=="revision":current["revision"]="new"
        if fault=="generation":current["generation"]+=1
        if fault=="digest":r["content_sha256"]="0"*64
        if fault=="model":r["model"]="local/qwen4-35b-a3b"
        return r
    run.preflight=None
    def load():
        if fault=="loader" and called:raise RuntimeError("projection unavailable")
        return copy.deepcopy(current)
    e=module.FleetExecutor(neo_factory=FakeFactory(state),projection_loader=load,core_dispatch=run,
                           router_runner=lambda *_:pytest.fail("legacy fallback"))
    e._list_ready_llm_tasks=lambda *_:tasks
    try:
        assert e.run_once()["claimed"]==1
        wait_until_idle(e)
        assert called==[True] and not state.completed
    finally:e.stop()

def test_projection_loader_cancellation_prevents_token_issue():
    alias="local/inkling-2-mini"
    p=projected(alias)
    projection=module.ProjectionInventory.from_document({
        "generation":p.generation,"revision":"core","expires_at_ms":p.expires_at_ms,
        "providers":p.providers})
    cancelled=threading.Event()
    def load():
        cancelled.set()
        return projection
    def forbidden(*args,**kwargs):
        pytest.fail("side effect after cancellation")
    dispatch=CoreExecutorDispatch(forbidden,forbidden,forbidden,forbidden,
                                  projection_loader=load)
    with pytest.raises(PermissionError,match="cancelled"):
        dispatch(alias=alias,request="Review",task_id="task1",claim_id="claim1",
                 agent_id="agent1",projection=projection,task_family="engineering",
                 cancel_event=cancelled,neo_factory=forbidden,wall_seconds=10)


def test_default_families_cover_all_core_harnesses():
    from assistx.core_executor_dispatch import DEFAULT_FAMILY
    assert set(DEFAULT_FAMILY) == set(CORE_HARNESSES)
    assert DEFAULT_FAMILY["local/qwen4-35b-a3b-strata"] == "reasoning"
