"""Read-only, bounded operator trace projection; no raw event payloads."""
from datetime import datetime, timezone
import re

_ID = re.compile(r"[A-Za-z0-9_.:/-]{1,128}")
_TYPE = re.compile(r"[a-z][a-z0-9_]{0,31}(?:\.[a-z][a-z0-9_]{0,31}){1,3}")


def valid_id(value):
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _integer(value):
    return value if type(value) is int and 0 <= value <= 10_000_000_000_000 else None


def project_index(raw, account_id):
    if not isinstance(raw, dict) or not isinstance(raw.get("traces"), list):
        raise ValueError("trace index unavailable")
    rows = []
    seen = set()
    for row in raw["traces"][:25]:
        if not isinstance(row, dict):
            continue
        cid = row.get("correlation_id")
        outcome = row.get("outcome")
        if not valid_id(cid) or cid in seen or outcome not in ("open", "completed", "failed"):
            continue
        seen.add(cid)
        rows.append({"correlation_id": cid, "outcome": outcome,
                     **{key: _integer(row.get(key)) for key in
                        ("events", "last_ts_ms", "duration_ms")}})
    return {"schema_version": 1, "source": "assistx_trace_index",
            "scope": "fleet_operator", "account_id": account_id,
            "observed_at": datetime.now(timezone.utc).isoformat(), "traces": rows}


def read_index(account_id):
    from .neo4j_client import Neo4jClient
    from .swarm_core import list_traces
    neo = Neo4jClient()
    try:
        return project_index(list_traces(neo, limit=25, offset=0), account_id)
    finally:
        neo.close()


_LOOP_KINDS = frozenset({
    "agentloop.inference.started","agentloop.inference.received","agentloop.inference.unconfirmed",
    "agentloop.tool.started","agentloop.tool.received","agentloop.tool.unconfirmed",
    "agentloop.run.completed","agentloop.run.publication_denied","agentloop.run.denied",
    "agentloop.run.invalid_result","agentloop.run.invalid_tool_result","agentloop.run.tool_rejected",
    "agentloop.run.budget_exhausted","agentloop.run.repeated_tool",
})
_PROFILES = frozenset({"lfm3","inkling","qwen","ornith","omni","omni_text"})
_TOOLS = frozenset({"knowledge.read","trace.read","fleet.read"})


def _loop_projection(record, kind):
    if (record.get("source")!="model_specific_agent_loop" or kind not in _LOOP_KINDS
            or not isinstance(record.get("agent_profile"),str) or record["agent_profile"] not in _PROFILES
            or type(record.get("agent_round")) is not int or not 1<=record["agent_round"]<=6):
        return None
    model=record.get("model_handle")
    if not isinstance(model,str) or not 1<=len(model)<=256 or any(not 32<=ord(c)<127 for c in model):
        return None
    result={"profile":record["agent_profile"],"round":record["agent_round"],"model_handle":model}
    tool=record.get("tool")
    if kind.startswith("agentloop.tool."):
        if not isinstance(tool,str) or tool not in _TOOLS:
            return None
        result["tool"]=tool
    counts=[record.get(key) for key in ("prompt_tokens","completion_tokens","total_tokens")]
    if (kind=="agentloop.inference.received" and record.get("usage_source")=="provider_reported"
            and all(type(n) is int and 0<=n<=1_000_000_000 for n in counts[:2])
            and type(counts[2]) is int and counts[2]==sum(counts[:2])):
        result["usage"]=dict(zip(("prompt_tokens","completion_tokens","total_tokens"),counts))
        result["usage_source"]="provider_reported"
    return result


def project_events(records):
    rows = []
    for record in records[:100]:
        if not isinstance(record, dict):
            continue
        ts = _integer(record.get("ts_ms"))
        kind = record.get("event_type")
        if ts is None or not isinstance(kind, str) or not _TYPE.fullmatch(kind):
            continue
        event={"ts_ms": ts, "event_type": kind}
        loop=_loop_projection(record,kind)
        if loop is not None:
            event["agent_loop"]=loop
        rows.append(event)
    return rows


def read_timeline(correlation_id, account_id):
    if not valid_id(correlation_id):
        raise ValueError("invalid trace identifier")
    from .neo4j_client import Neo4jClient
    neo = Neo4jClient()
    try:
        with neo._session() as session:
            records = [dict(row) for row in session.run(
                """MATCH (:TraceGroup {correlation_id:$cid})-[:HAS_EVENT]->(t:TraceEvent)
                RETURN t.ts_ms AS ts_ms, t.event_type AS event_type,
                       t.source AS source,t.agent_profile AS agent_profile,
                       t.agent_round AS agent_round,t.model_handle AS model_handle,t.tool AS tool,
                       t.prompt_tokens AS prompt_tokens,t.completion_tokens AS completion_tokens,
                       t.total_tokens AS total_tokens,t.token_usage_source AS usage_source
                ORDER BY ts_ms ASC, event_type ASC LIMIT 101""", {"cid": correlation_id})]
    finally:
        neo.close()
    if not records:
        return None
    return {"schema_version": 1, "source": "assistx_trace_index",
            "scope": "fleet_operator", "account_id": account_id,
            "correlation_id": correlation_id, "truncated": len(records) > 100,
            "events": project_events(records)}
