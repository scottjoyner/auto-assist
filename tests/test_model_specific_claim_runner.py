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
              "max_input_tokens":4096,"max_output_tokens":4096,
              "owner_issuer":"synthetic-issuer","owner_subject":"synthetic-owner",
              "exp":9999999999}
    active = {"value":True,"status":"RUNNING"}
    monkeypatch.setattr(executor_claims,"read_claim_state",lambda *_:{"active":active["value"],"status":active["status"],
        "owner_issuer":"synthetic-issuer","owner_subject":"synthetic-owner",
        "projection_expires_at_ts":9999999999000,"kind":"synthetic-agent-loop"})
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


def test_real_dual_audience_signature_and_owner_boundary(monkeypatch):
    import time
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from assistx.executor_security import ExecutorTokenCodec
    args,claims,active,events,calls,tools=fixture(monkeypatch)
    now=int(time.time())
    signed={**claims,"iss":"assistx","iat":now,"nbf":now,"exp":now+60,
            "jti":"synthetic-jti","aud":["assistx-executor","auto-router"]}
    signer=ExecutorTokenCodec(private_key=Ed25519PrivateKey.generate())
    args["codec"]=ExecutorTokenCodec(public_key=signer.public_key)
    for invalid in [
        {**signed,"aud":["assistx-executor"]},
        {**signed,"owner_subject":"other-owner"},
        {**signed,"mobile_artifact_scope":{"model_handle":"admitted-model"}},
    ]:
        args["token"]=signer.encode(invalid)
        assert run_claimed_model_loop(**args).status=="denied"
        assert not calls and not events
    args["token"]=signer.encode(signed)
    assert run_claimed_model_loop(**args).status=="completed"
    assert len(calls)==2 and all(row[0]==args["token"] for row in calls)


def test_claim_cannot_outlive_projection(monkeypatch):
    args,claims,active,events,calls,tools=fixture(monkeypatch)
    claims["exp"]+=1
    assert run_claimed_model_loop(**args).status=="denied"
    assert not calls and not events


@pytest.mark.parametrize("status",["PAUSING","PAUSED",None])
def test_preemption_before_new_loop_has_no_effects(monkeypatch,status):
    args,claims,active,events,calls,tools=fixture(monkeypatch)
    active["status"]=status
    assert run_claimed_model_loop(**args).status=="denied"
    assert not events and not calls and not tools


def test_pause_after_first_inference_keeps_usage_but_stops_tool(monkeypatch):
    args,claims,active,events,calls,tools=fixture(monkeypatch)
    original=args["broker"]
    def pausing(*a):
        result=original(*a)
        active["status"]="PAUSING"
        return result
    args["broker"]=pausing
    result=run_claimed_model_loop(**args)
    assert result.status=="denied" and not result.text
    assert len(calls)==1 and not tools
    assert sum(e.get("total_tokens",0) for e in events)==8


def test_pause_during_tool_prevents_second_round(monkeypatch):
    args,claims,active,events,calls,tools=fixture(monkeypatch)
    original=args["evidence_reader"]
    def pausing(*a):
        value=original(*a)
        active["status"]="PAUSING"
        return value
    args["evidence_reader"]=pausing
    result=run_claimed_model_loop(**args)
    assert result.status=="denied" and not result.text
    assert len(calls)==1 and len(tools)==1
