import pytest
from assistx.agent_loop_trace_summary import summarize,enrich_index

CID="agentloop:"+"a"*64


def event(kind,n=1,**kw):
    return {"source":"model_specific_agent_loop","profile":"qwen",
            "model_handle":"model:v1:"+"b"*32,"round":n,"kind":"agentloop."+kind,**kw}


def received(n=1,prompt=0,completion=5):
    return event("inference.received",n,prompt_tokens=prompt,
                 completion_tokens=completion,total_tokens=prompt+completion,
                 usage_source="provider_reported")


def test_unique_rounds_and_real_zero():
    data=summarize([event("inference.started"),received(),
          event("tool.started"),event("tool.received"),
          event("inference.started",2),received(2,20,7),event("run.completed",2)])
    assert data["usage"]=={"prompt_tokens":20,"completion_tokens":12,"total_tokens":32}
    assert data["rounds_with_usage"]==2
    assert [r["round"] for r in data["agent_rounds"]]==[1,2]
    assert data["agent_rounds"][0]["usage"]["prompt_tokens"]==0
    assert data["usage_coverage"]=="complete"
    assert data["outcome"]=="completed"


def test_unknown_and_missing_usage_not_zero():
    data=summarize([event("inference.started"),received(),event("inference.started",2),
                    event("inference.unconfirmed",2)])
    assert data["outcome"]=="open"
    assert data["usage_coverage"]=="partial"
    assert data["usage"]["total_tokens"]==5
    data=summarize([event("inference.started"),event("inference.received"),
                    event("run.completed")])
    assert data["usage"] is None
    assert data["usage_coverage"]=="unavailable"


@pytest.mark.parametrize("terminal",["run.publication_denied","run.denied","run.invalid_result",
    "run.invalid_tool_result","run.tool_rejected","run.budget_exhausted","run.repeated_tool"])
def test_terminal_denial_overrides_completed(terminal):
    assert summarize([event("inference.started"),received(),
            event("run.completed"),event(terminal)])["outcome"]=="failed"


@pytest.mark.parametrize("rows",[[received()],
    [event("inference.started"),received(),received()],
    [event("inference.started"),{**received(),"profile":"inkling"}],
    [event("inference.started")]*33,
    [event("inference.started"),{**received(),"source":"untrusted"}]])
def test_invalid_or_duplicate_evidence_fails_closed(rows):
    assert summarize(rows) is None


def test_index_enrichment_never_scans_other_ids():
    calls=[]
    class Session:
        def run(self,query,params):
            calls.append(params)
            assert "LIMIT 33" in query
            return [{"cid":CID,"records":[event("inference.started"),received(),
                         event("run.completed"),event("run.publication_denied")]}]
    traces=[{"correlation_id":CID,"outcome":"completed"},{"correlation_id":"legacy","outcome":"completed"},
            {"correlation_id":"agentloop:"+"c"*64,"outcome":"completed"}]
    enrich_index(Session(),traces)
    assert calls==[{"ids":[CID,"agentloop:"+"c"*64]}]
    assert traces[0]["outcome"]=="failed"
    assert traces[0]["agent_loop"]["usage"]["total_tokens"]==5
    assert "agent_loop" not in traces[1]
    assert traces[2]["outcome"]=="open"


def test_invalid_completion_without_received_round_is_not_success():
    assert summarize([event("run.completed")]) is None
    assert summarize([event("inference.started",2),received(2),event("run.completed",2)]) is None
    assert summarize([event("inference.started"),received(),event("inference.started",2),
                      event("run.completed")]) is None
