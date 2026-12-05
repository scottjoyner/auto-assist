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
from uuid import uuid4
from dataclasses import replace
from assistx.core_completion_evidence import BrokerCompletion, response_digest, validate_broker_completion
from assistx.core_endpoint_harnesses import resolve_projected_endpoint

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
        payload = {"model":h.provider_model,"choices":[{"finish_reason":"stop","message":{"role":"assistant","content":'{"answer":"Completed reviewed work"}'}}],
                   "usage":{"prompt_tokens":8,"completion_tokens":2,"total_tokens":10}}
        endpoint = model.projected_endpoint
        return BrokerCompletion(payload,str(uuid4()),cid,index,endpoint.policy.node_id,endpoint.runtime_id,
                                endpoint.model_instance_id,h.provider_model,endpoint.artifact_fingerprint,response_digest(payload))
    dispatch=CoreExecutorDispatch(lambda *a:"fixture-token",broker,args["evidence_reader"],
                                  args["count_tokens"],args["journal_factory"],args["codec"],require_completion_evidence=True)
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
        assert result["execution_attribution_source"]=="trusted_broker_reported_completion"
        assert result["hardware_attested"] is False
        assert result["completion_evidence_rounds"]==1
        assert result["completion_evidence"][0]["usage"]["total_tokens"]==10
        recorded = [event for event in events if event["stage"] == "inference_completed"]
        assert len(recorded) == 1
        assert recorded[0]["completion_evidence"] == result["completion_evidence"][0]
        assert "Completed reviewed work" not in str(recorded)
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
        inkling="local/inkling-2-mini";ornith="local/ornith-1.5-35b"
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


def test_terminal_evidence_rejects_wrong_round_identity_and_payload():
    alias = "local/inkling-2-mini"
    endpoint = resolve_projected_endpoint(projected(alias), alias)
    cid = "agentloop:" + "a"*64
    payload = {"model": endpoint.policy.provider_model,
               "choices": [{"finish_reason": "stop"}],
               "usage": {"prompt_tokens": 0, "completion_tokens": 2, "total_tokens": 2}}
    value = BrokerCompletion(payload, str(uuid4()), cid, 1, endpoint.policy.node_id,
                             endpoint.runtime_id, endpoint.model_instance_id,
                             endpoint.policy.provider_model, endpoint.artifact_fingerprint,
                             response_digest(payload))
    detached, evidence = validate_broker_completion(value, endpoint, cid, 1)
    assert detached == payload and detached is not payload
    assert evidence["usage"]["prompt_tokens"] == 0
    assert evidence["hardware_attested"] is False
    for invalid in [replace(value, round=True), replace(value, round=2),
                    replace(value, correlation_id="agentloop:"+"b"*64),
                    replace(value, router_request_id="not-a-uuid"),
                    replace(value, runtime_instance_id="wrong"),
                    replace(value, artifact_fingerprint="wrong"),
                    replace(value, response_sha256="0"*64)]:
        with pytest.raises(ValueError):
            validate_broker_completion(invalid, endpoint, cid, 1)
    with pytest.raises(ValueError):
        validate_broker_completion(payload, endpoint, cid, 1)


@pytest.mark.parametrize("required", [False, True])
def test_plain_provider_payload_never_invents_router_attribution(monkeypatch, required):
    alias = "local/inkling-2-mini"
    p = projected(alias)
    h = CORE_HARNESSES[alias]
    args, claims, active, events, calls, tools = fixture(monkeypatch)
    claims.update(allowed_model_aliases=[alias])
    def broker(*a):
        return {"model": h.provider_model, "router_request_id": str(uuid4()),
                "choices": [{"finish_reason": "stop", "message": {"role":"assistant","content":'{"answer":"Done"}'}}]}
    dispatch = CoreExecutorDispatch(lambda *a:"fixture-token", broker, args["evidence_reader"],
                                   args["count_tokens"], args["journal_factory"], args["codec"],
                                   require_completion_evidence=required)
    result = dispatch(alias=alias, task_family="engineering", request="Review",
                      task_id=claims["task_id"], claim_id=claims["claim_id"], agent_id=claims["agent_id"],
                      projection=p, neo_factory=args["neo_factory"], cancel_event=threading.Event(), wall_seconds=60)
    if required:
        assert result is None
    else:
        assert result["execution_attribution_source"] == "projected_binding_only"
        assert result["completion_evidence"] is None
        assert result["completion_evidence_rounds"] == 0
        assert all("completion_evidence" not in event for event in events)



def test_terminal_evidence_journaled_even_if_final_delivery_revoked(monkeypatch):
    alias = "local/inkling-2-mini"
    p = projected(alias)
    h = CORE_HARNESSES[alias]
    args, claims, active, events, calls, tools = fixture(monkeypatch)
    claims.update(allowed_model_aliases=[alias])
    original = args["journal_factory"]
    def journal_factory(identity):
        sink = original(identity)
        def emit(event):
            sink(event)
            if event["stage"] == "inference_completed":
                active["value"] = False
        return emit
    def broker(token, model, request, timeout, cid, index):
        endpoint = model.projected_endpoint
        payload = {"model": h.provider_model, "choices": [{"finish_reason": "stop",
                   "message": {"role": "assistant", "content": '{"answer":"private result"}'}}],
                   "usage": {"prompt_tokens": 8, "completion_tokens": 2, "total_tokens": 10}}
        return BrokerCompletion(payload, str(uuid4()), cid, index, endpoint.policy.node_id,
                                endpoint.runtime_id, endpoint.model_instance_id, h.provider_model,
                                endpoint.artifact_fingerprint, response_digest(payload))
    dispatch = CoreExecutorDispatch(lambda *a: "fixture-token", broker, args["evidence_reader"],
                                    args["count_tokens"], journal_factory, args["codec"],
                                    require_completion_evidence=True)
    result = dispatch(alias=alias, task_family="engineering", request="Review",
                      task_id=claims["task_id"], claim_id=claims["claim_id"], agent_id=claims["agent_id"],
                      projection=p, neo_factory=args["neo_factory"], cancel_event=threading.Event(), wall_seconds=60)
    assert result is None
    received = [event for event in events if event["stage"] == "inference_completed"]
    assert len(received) == 1 and received[0]["completion_evidence"]["usage"]["total_tokens"] == 10
    assert "private result" not in str(events)
