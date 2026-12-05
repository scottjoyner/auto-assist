"""Read-only, bounded operator trace projection; no raw event payloads."""
from datetime import datetime, timezone
from collections import Counter
import json
import re

from .core_completion_evidence import completion_journal_json

_ID = re.compile(r"[A-Za-z0-9_.:/-]{1,128}")
_TYPE = re.compile(r"[a-z][a-z0-9_]{0,31}(?:\.[a-z][a-z0-9_]{0,31}){1,3}")


def valid_id(value):
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _integer(value):
    return value if type(value) is int and 0 <= value <= 10_000_000_000_000 else None


def _usage_projection(summary, rounds):
    """Only emit bounded same-snapshot usage whose exact rounds reconcile."""
    fields={"profile","rounds_started","rounds_received","rounds_with_usage",
            "usage_coverage","usage","usage_source"}
    limits={"lfm3":2,"inkling":4,"qwen":6,"ornith":4,"omni":2}
    if not isinstance(summary,dict) or set(summary)!=fields or not isinstance(rounds,list):
        return None
    p=summary["profile"]
    if not isinstance(p,str) or p not in limits:
        return None
    a,b,c=(summary[k] for k in ("rounds_started","rounds_received","rounds_with_usage"))
    if not all(type(n) is int for n in (a,b,c)) or not 0<=c<=b<=a<=limits[p] or len(rounds)!=b:
        return None
    keys=("prompt_tokens","completion_tokens","total_tokens")
    safe=[]
    counted=[]
    for i,r in enumerate(rounds,1):
        if (not isinstance(r,dict) or set(r)!={"profile","round","usage","usage_source"}
                or r["profile"]!=p or type(r["round"]) is not int or r["round"]!=i):
            return None
        u=r["usage"]
        if u is None:
            if r["usage_source"] is not None:
                return None
        else:
            if (not isinstance(u,dict) or set(u)!=set(keys) or
                r["usage_source"]!="provider_reported" or
                any(type(u[k]) is not int or not 0<=u[k]<=1_000_000_000 for k in keys[:2]) or
                type(u[keys[2]]) is not int or u[keys[2]]!=u[keys[0]]+u[keys[1]]):
                return None
            counted.append(u)
        safe.append({"profile":p,"round":i,"usage":u,"usage_source":r["usage_source"]})
    total={k:sum(u[k] for u in counted) for k in keys} if counted else None
    supplied=summary["usage"]
    if (len(counted)!=c or (total is not None and
            (not isinstance(supplied,dict) or set(supplied)!=set(keys) or
             any(type(supplied[k]) is not int for k in keys))) or supplied!=total or
            summary["usage_source"]!=("provider_reported" if counted else None)):
        return None
    coverage=summary["usage_coverage"]
    if (coverage not in ("complete","partial","unavailable") or
        (coverage=="complete" and not a==b==c>0) or
        (coverage=="partial" and not counted) or
        (coverage=="unavailable" and counted)):
        return None
    return {"agent_loop":{k:summary[k] for k in fields},"agent_rounds":safe}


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
        item={"correlation_id": cid, "outcome": outcome,
              **{key: _integer(row.get(key)) for key in
                 ("events", "last_ts_ms", "duration_ms")}}
        if re.fullmatch(r"agentloop:[0-9a-f]{64}",cid):
            projected=_usage_projection(row.get("agent_loop"),row.get("agent_rounds"))
            if projected is not None:
                item.update(projected)
        rows.append(item)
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


def _completion_projection(record, loop, correlation_id, router_counts):
    """Only a canonical, journal-bound receipt can contribute execution identity."""
    raw = record.get("completion_json")
    router = record.get("router_request_id")
    if (not isinstance(raw, str) or len(raw) > 8192
            or not isinstance(router, str) or router_counts[router] != 1
            or record.get("event_correlation_id") != correlation_id):
        return None
    # A missing usage report differs from malformed persisted usage.
    if "usage" not in loop and any(record.get(key) is not None for key in
                                  ("prompt_tokens", "completion_tokens", "total_tokens", "usage_source")):
        return None
    try:
        value = json.loads(raw)
        canonical = completion_journal_json(
            value, correlation_id=correlation_id, round_number=loop["round"],
            model_handle=loop["model_handle"], usage=loop.get("usage"))
        # Writer uses exact canonical JSON; reject duplicate keys and any mutation.
        if canonical != raw or value["router_request_id"] != router:
            return None
        return value
    except (ValueError, TypeError, KeyError, RecursionError, UnicodeError):
        return None


def _physical_projection(record, loop, correlation_id, physical_counts):
    raw = record.get("physical_completion_json")
    execution = record.get("physical_execution_id")
    if (not isinstance(raw,str) or len(raw)>8192 or not isinstance(execution,str)
            or physical_counts[execution]!=1 or record.get("event_correlation_id")!=correlation_id):
        return None
    if "usage" not in loop and any(record.get(k) is not None for k in
                                  ("prompt_tokens","completion_tokens","total_tokens","usage_source")):
        return None
    try:
        from .core_physical_completion import journal_json
        value=json.loads(raw)
        canonical=journal_json(value,correlation_id=correlation_id,round_number=loop["round"],
                               model_handle=loop["model_handle"],usage=loop.get("usage"))
        if canonical!=raw or value["physical_execution_id"]!=execution:
            return None
        return value
    except (ValueError,TypeError,KeyError,RecursionError,UnicodeError):
        return None


def project_events(records, correlation_id=None):
    # Scope duplicate detection to the visible bounded timeline, never the fleet.
    router_counts = Counter(row["router_request_id"] for row in records[:100]
                            if isinstance(row, dict) and isinstance(row.get("router_request_id"), str))
    physical_counts = Counter(row["physical_execution_id"] for row in records[:100]
                              if isinstance(row,dict) and isinstance(row.get("physical_execution_id"),str))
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
            if kind == "agentloop.inference.received":
                has_router = any(record.get(k) is not None for k in ("completion_json","router_request_id"))
                has_physical = any(record.get(k) is not None for k in ("physical_completion_json","physical_execution_id"))
                # No mapping between namespaces exists. A dual claim is ambiguous.
                if has_router and not has_physical:
                    receipt = _completion_projection(record, loop, correlation_id, router_counts)
                    if receipt is not None:
                        loop["completion_evidence"] = receipt
                if has_physical and not has_router:
                    receipt = _physical_projection(record,loop,correlation_id,physical_counts)
                    if receipt is not None:
                        loop["physical_completion_evidence"] = receipt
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
                       t.total_tokens AS total_tokens,t.token_usage_source AS usage_source,
                       t.correlation_id AS event_correlation_id,
                       t.agent_completion_json AS completion_json,
                       t.agent_router_request_id AS router_request_id,
                       t.agent_physical_completion_json AS physical_completion_json,
                       t.agent_physical_execution_id AS physical_execution_id
                ORDER BY ts_ms ASC, event_type ASC LIMIT 101""", {"cid": correlation_id})]
    finally:
        neo.close()
    if not records:
        return None
    result={"schema_version": 1, "source": "assistx_trace_index",
            "scope": "fleet_operator", "account_id": account_id,
            "correlation_id": correlation_id, "truncated": len(records) > 100,
            "events": project_events(records, correlation_id)}
    # Derive from this exact timeline observation, never from the older index.
    from .agent_loop_trace_summary import is_loop_id,summarize
    if is_loop_id(correlation_id) and not result["truncated"] and len(result["events"])==len(records):
        summary=summarize([{"source":r.get("source"),"profile":r.get("agent_profile"),
                            "round":r.get("agent_round"),"kind":r.get("event_type"),
                            **{k:r.get(k) for k in ("model_handle","prompt_tokens","completion_tokens",
                                                   "total_tokens","usage_source")}} for r in records])
        if summary is not None:
            projected=_usage_projection({k:v for k,v in summary.items()
                                         if k not in ("outcome","agent_rounds","model_handle")},
                                        summary["agent_rounds"])
            if projected is not None:
                result.update(projected)
                result["loop_outcome"]=summary["outcome"]
    return result
