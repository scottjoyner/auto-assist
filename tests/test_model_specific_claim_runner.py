import json
from types import SimpleNamespace
import pytest
from assistx import executor_claims, fleet_supply_effect_gate
from assistx.model_specific_agent_loop import Binding
from assistx.model_specific_claim_runner import ClaimedModel, run_claimed_model_loop
from assistx.model_specific_graph_journal import reserve_graph_journal


def fixture(monkeypatch):
    claims = {"task_id":"task1","claim_id":"claim1","agent_id":"agent1","projection_generation":7,
              "scopes":["inference","context","complete"],"allowed_tools":["knowledge.read"],
              "allowed_model_aliases":["selected-alias"],"max_attempts":2,
              "max_input_tokens":4096,"max_output_tokens":4096}
    active = {"value":True}
    monkeypatch.setattr(executor_claims,"read_claim_state",lambda *_:{"active":active["value"]})
    def assert_claim(_claims,state):
        if state["active"] is not True:
            raise PermissionError("revoked")
    monkeypatch.setattr(executor_claims,"assert_claim_matches",assert_claim)
    monkeypatch.setattr(fleet_supply_effect_gate,"current_supply_permits_effect",lambda *_:SimpleNamespace(allowed=True))
    model = ClaimedModel(Binding("admitted-model","inkling"),"selected-alias","exact-provider",4096)
    events, calls, tools = [],[],[]
    responses = iter([{"tool":"knowledge.read","query":"find evidence"},{"answer":"final answer"}])
    def broker(token, selected, payload, timeout, correlation_id, index):
        calls.append((token,selected,payload,correlation_id,index))
        return {"model":"exact-provider","choices":[{"finish_reason":"stop","message":
                {"role":"assistant","content":json.dumps(next(responses))}}],
                "usage":{"prompt_tokens":5,"completion_tokens":3,"total_tokens":8}}
    def tool(token,task_id,name,query,timeout):
        tools.append((task_id,name))
        return "private evidence"
    journal = set()
    def reserve(identity):
        key = identity["correlation_id"]
        if key in journal:
            raise RuntimeError("run exists")
        journal.add(key)
        return events.append
    args = dict(token="fixture-token",model=model,request="private prompt",task_id="task1",claim_id="claim1",agent_id="agent1",
                projection=SimpleNamespace(generation=7),neo_factory=lambda:SimpleNamespace(close=lambda:None),
                broker=broker,evidence_reader=tool,count_tokens=lambda *_:100,journal_factory=reserve,
                codec=SimpleNamespace(decode=lambda *_args,**_kw:dict(claims)))
    return args,claims,active,events,calls,tools


def test_composed_claim_loop_and_replay(monkeypatch):
    args,claims,active,events,calls,tools = fixture(monkeypatch)
    result = run_claimed_model_loop(**args)
    assert result.status == "completed" and result.text == "final answer"
    assert len(calls) == 2 and tools == [("task1","knowledge.read")]
    assert calls[0][3] == calls[1][3] == events[0]["correlation_id"]
    assert calls[1][4] == 2
    assert "private evidence" in calls[1][2]["messages"][1]["content"]
    assert "private" not in str(events)
    assert sum(x.get("total_tokens",0) for x in events) == 16
    with pytest.raises(RuntimeError):
        run_claimed_model_loop(**args)
    assert len(calls) == 2


def test_wrong_alias_denied_before_journal_or_dispatch(monkeypatch):
    args,claims,active,events,calls,tools = fixture(monkeypatch)
    claims["allowed_model_aliases"] = ["other"]
    assert run_claimed_model_loop(**args).status == "denied"
    assert not events and not calls


def test_missing_tool_scope_denies_tool(monkeypatch):
    args,claims,active,events,calls,tools = fixture(monkeypatch)
    claims["allowed_tools"] = []
    assert run_claimed_model_loop(**args).status == "denied"
    assert len(calls) == 1 and not tools


def test_claim_attempt_limit(monkeypatch):
    args,claims,active,events,calls,tools = fixture(monkeypatch)
    claims["max_attempts"] = 1
    assert run_claimed_model_loop(**args).status == "budget_exhausted"
    assert len(calls) == 1 and not tools


def test_claim_revoked_after_inference(monkeypatch):
    args,claims,active,events,calls,tools = fixture(monkeypatch)
    def broker(*_):
        active["value"] = False
        return {"model":"exact-provider","choices":[{"finish_reason":"stop","message":{"role":"assistant","content":"{\"answer\":\"private\"}"}}]}
    args["broker"] = broker
    result = run_claimed_model_loop(**args)
    assert result.status == "denied" and not result.text


def test_graph_journal_only_writes_allowlisted_metadata(monkeypatch):
    from assistx import model_specific_graph_journal as journal
    writes = []
    monkeypatch.setattr(journal,"_write",lambda factory,statement,params,expected:writes.append((statement,params,expected)))
    identity = {"correlation_id":"agentloop:"+"a"*64,"task_id":"task","claim_id":"claim","agent_id":"agent",
                "projection_generation":7,"model_handle":"model","profile":"lfm3"}
    emit = reserve_graph_journal(lambda:None,identity)
    event = {**identity,"stage":"inference_completed","round":1,"prompt_tokens":0,"completion_tokens":2,
             "total_tokens":2,"usage_source":"provider_reported","payload":"private"}
    emit(event)
    assert writes[1][1]["total"] == 2 and writes[1][1]["prompt"] == 0
    assert "private" not in str(writes)
    assert writes[1][1]["kind"] == "agentloop.inference.received"
    with pytest.raises(RuntimeError):
        emit(event)
    with pytest.raises(ValueError):
        emit({**event,"stage":"tool_start","tool":"shell.exec"})



def test_graph_journal_preserves_exact_completion_metadata_and_rejects_aliases(monkeypatch):
    from assistx import model_specific_graph_journal as journal
    from uuid import uuid4
    writes = []
    monkeypatch.setattr(journal, "_write", lambda factory, statement, params, expected: writes.append((statement, params, expected)))
    cid = "agentloop:" + "a" * 64
    identity = {"correlation_id": cid, "task_id": "task", "claim_id": "claim", "agent_id": "agent",
                "projection_generation": 7, "model_handle": "exact-instance", "profile": "inkling"}
    emit = reserve_graph_journal(lambda: None, identity)
    usage = {"prompt_tokens": 0, "completion_tokens": 2, "total_tokens": 2}
    evidence = {"schema_version": 1, "source": "trusted_broker_reported_completion", "hardware_attested": False,
                "correlation_id": cid, "round": 1, "router_request_id": str(uuid4()), "response_sha256": "a" * 64,
                "node_id": "fixture", "runtime_instance_id": "runtime", "model_instance_id": "exact-instance",
                "provider_model": "provider", "artifact_fingerprint": "artifact",
                "usage": usage, "usage_source": "provider_reported"}
    event = {**identity, "stage": "inference_completed", "round": 1, **usage,
             "usage_source": "provider_reported", "completion_evidence": evidence, "payload": "private"}
    for invalid in [
        {**evidence, "response_sha256": "bad"},
        {**evidence, "model_instance_id": "wrong"},
        {**evidence, "round": True},
        {**evidence, "usage": {"prompt_tokens": False, "completion_tokens": 2, "total_tokens": 2}},
        {**evidence, "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}},
        {**evidence, "payload": "private"},
    ]:
        with pytest.raises(ValueError):
            emit({**event, "completion_evidence": invalid})
    with pytest.raises(ValueError):
        emit({**event, "stage": "inference_start"})
    assert len(writes) == 1
    emit(event)
    params = writes[-1][1]
    assert json.loads(params["completion_evidence"]) == evidence
    assert params["router_request_id"] == evidence["router_request_id"]
    assert "private" not in str(writes)
    with pytest.raises(ValueError):
        emit({**event, "round": 2, "completion_evidence": {**evidence, "round": 2}})
    assert len(writes) == 2
