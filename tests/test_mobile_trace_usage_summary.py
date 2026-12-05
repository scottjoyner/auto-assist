from assistx.agent_loop_trace_summary import summarize
from assistx.mobile_trace_projection import project_index,read_timeline
from types import SimpleNamespace
import sys

CID="agentloop:"+"a"*64
MODEL="model:v1:"+"b"*32
ACCOUNT="tailscale:fixture"


def event(kind,n=1,**kw):
    return {"source":"model_specific_agent_loop","profile":"qwen",
            "model_handle":MODEL,"round":n,"kind":"agentloop."+kind,**kw}


def records():
    return [event("inference.started"),event("inference.received",prompt_tokens=0,
             completion_tokens=5,total_tokens=5,usage_source="provider_reported"),
             event("tool.started"),event("tool.received"),
             event("inference.started",2),event("inference.unconfirmed",2)]


def index_row():
    rollup=summarize(records())
    return {"correlation_id":CID,"outcome":rollup["outcome"],"events":6,
            "last_ts_ms":10,"duration_ms":5,"agent_rounds":rollup["agent_rounds"],
            "agent_loop":{k:v for k,v in rollup.items()
                          if k not in ("outcome","agent_rounds","model_handle")}}


def test_native_index_preserves_exact_aggregate_and_legacy_metadata():
    row=index_row()
    raw=project_index({"traces":[row,{"correlation_id":"legacy","outcome":"open"}]},ACCOUNT)
    assert raw["traces"][0]["agent_loop"]==row["agent_loop"]
    assert raw["traces"][0]["agent_rounds"]==row["agent_rounds"]
    assert "agent_loop" not in raw["traces"][1]
    assert MODEL not in str(raw)


def test_inconsistent_aggregate_dropped_without_erasing_trace():
    for change in ({"rounds_received":2},{"usage_coverage":"complete"},
                   {"usage":{"prompt_tokens":False,"completion_tokens":5,"total_tokens":5}},
                   {"model_handle":MODEL}):
        row=index_row()
        row["agent_loop"].update(change)
        value=project_index({"traces":[row]},ACCOUNT)["traces"][0]
        assert value["correlation_id"]==CID
        assert "agent_loop" not in value and "agent_rounds" not in value


def test_timeline_recomputes_fresh_usage(monkeypatch):
    graph_rows=[]
    for i,r in enumerate(records()):
        graph_rows.append({**r,"ts_ms":i,"event_type":r["kind"],
                           "agent_profile":r["profile"],"agent_round":r["round"],
                           "tool":"knowledge.read" if ".tool." in r["kind"] else None})
    class Session:
        def __enter__(self): return self
        def __exit__(self,*args): pass
        def run(self,query,params):
            assert params=={"cid":CID}
            return graph_rows
    class Neo:
        def _session(self): return Session()
        def close(self): pass
    monkeypatch.setitem(sys.modules,"assistx.neo4j_client",SimpleNamespace(Neo4jClient=Neo))
    value=read_timeline(CID,ACCOUNT)
    assert value["agent_loop"]==index_row()["agent_loop"]
    assert value["loop_outcome"]=="open"
    assert value["agent_rounds"]==index_row()["agent_rounds"]
    graph_rows.extend(graph_rows*20)
    value=read_timeline(CID,ACCOUNT)
    assert value["truncated"] is True
    assert "agent_loop" not in value
