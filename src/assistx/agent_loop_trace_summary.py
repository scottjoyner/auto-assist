"""Bounded agent-loop usage rollup, never a task completion attestation.

Every reported round is counted once. Missing or contradictory evidence makes
coverage partial or unavailable, not an invented zero. The generic trace
index retains its legacy three-state vocabulary.
"""
import re

_PROFILES={"lfm3":2,"inkling":4,"qwen":6,"ornith":4,"omni":2}
_CID=re.compile(r"agentloop:[0-9a-f]{64}")
_FAILURES=frozenset({
    "agentloop.run.publication_denied","agentloop.run.denied",
    "agentloop.run.invalid_result","agentloop.run.invalid_tool_result",
    "agentloop.run.tool_rejected","agentloop.run.budget_exhausted",
    "agentloop.run.repeated_tool",
})
_UNCERTAIN=frozenset({"agentloop.inference.unconfirmed","agentloop.tool.unconfirmed"})


def is_loop_id(value):
    return isinstance(value,str) and _CID.fullmatch(value) is not None


def summarize(records):
    if not isinstance(records,list) or not 1<=len(records)<=32:
        return None
    profile=None
    model=None
    started=set()
    received=set()
    usage={}
    seen=set()
    events=set()
    for row in records:
        if not isinstance(row,dict) or row.get("source")!="model_specific_agent_loop":
            return None
        p,m,n,k=(row.get(x) for x in ("profile","model_handle","round","kind"))
        if (not isinstance(p,str) or p not in _PROFILES or
            not isinstance(m,str) or not 1<=len(m)<=256 or
            any(not 32<=ord(c)<127 for c in m) or
            type(n) is not int or not 1<=n<=_PROFILES[p] or
            not isinstance(k,str) or k not in {
              "agentloop.inference.started","agentloop.inference.received",
              "agentloop.tool.started","agentloop.tool.received",
              "agentloop.run.completed", *_FAILURES, *_UNCERTAIN}):
            return None
        if profile is None:
            profile,model=p,m
        if (p,m)!=(profile,model) or (n,k) in seen:
            return None
        seen.add((n,k)); events.add(k)
        if k=="agentloop.inference.started":
            started.add(n)
        if k=="agentloop.inference.received":
            received.add(n)
            a,b,c=(row.get(x) for x in ("prompt_tokens","completion_tokens","total_tokens"))
            if (row.get("usage_source")=="provider_reported"
                and all(type(v) is int and 0<=v<=1_000_000_000 for v in (a,b))
                and type(c) is int and c==a+b):
                usage[n]=(a,b,c)
    if not received<=started or (started and started!=set(range(1,max(started)+1))):
        return None
    if received and received!=set(range(1,max(received)+1)):
        return None
    completed_rounds={n for n,k in seen if k=="agentloop.run.completed"}
    if len(completed_rounds)>1 or (completed_rounds and (not received or completed_rounds!={max(received)} or started!=received)):
        return None
    # Any denied publication overrides a previously recorded result-ready
    # event. Unknown transport outcomes never become completed.
    outcome=("failed" if events&_FAILURES else "open" if events&_UNCERTAIN
             else "completed" if "agentloop.run.completed" in events else "open")
    complete=(bool(started) and started==received==set(usage)
              and not events&_UNCERTAIN)
    result={"profile":profile,"model_handle":model,"rounds_started":len(started),
            "rounds_received":len(received),"rounds_with_usage":len(usage),
            "usage_coverage":"complete" if complete else "partial" if usage else "unavailable",
            "outcome":outcome,
            "agent_rounds":[{"profile":profile,"round":n,
                             "usage":dict(zip(("prompt_tokens","completion_tokens","total_tokens"),usage[n])) if n in usage else None,
                             "usage_source":"provider_reported" if n in usage else None}
                            for n in sorted(received)]}
    if usage:
        result["usage"]={key:sum(v[i] for v in usage.values())
                         for i,key in enumerate(("prompt_tokens","completion_tokens","total_tokens"))}
        result["usage_source"]="provider_reported"
    else:
        result["usage"]=None
        result["usage_source"]=None
    return result


_QUERY="""
UNWIND $ids AS cid
MATCH (g:TraceGroup {correlation_id:cid})
CALL {
  WITH g
  MATCH (g)-[:HAS_EVENT]->(t:TraceEvent)
  RETURN t.source AS source,t.agent_profile AS profile,
         t.model_handle AS model_handle,t.agent_round AS round,
         t.event_type AS kind,t.prompt_tokens AS prompt_tokens,
         t.completion_tokens AS completion_tokens,t.total_tokens AS total_tokens,
         t.token_usage_source AS usage_source
  LIMIT 33
}
RETURN cid,collect({source:source,profile:profile,model_handle:model_handle,
    round:round,kind:kind,prompt_tokens:prompt_tokens,completion_tokens:completion_tokens,
    total_tokens:total_tokens,usage_source:usage_source}) AS records
"""


def enrich_index(session, traces):
    ids=list(dict.fromkeys(row["correlation_id"] for row in traces
                           if is_loop_id(row.get("correlation_id"))))[:200]
    if not ids:
        return
    rollups={}
    for row in session.run(_QUERY,{"ids":ids}):
        cid=row["cid"]
        if cid not in ids or cid in rollups:
            raise ValueError("unexpected loop summary identity")
        rollups[cid]=summarize(row["records"])
    for row in traces:
        cid=row.get("correlation_id")
        if not is_loop_id(cid):
            continue
        data=rollups.get(cid)
        if data is None:
            # Contradictory or missing event evidence is never completed.
            row["outcome"]="open"
            continue
        row["outcome"]=data["outcome"]
        row["agent_rounds"]=data["agent_rounds"]
        row["agent_loop"]={key:value for key,value in data.items() if key not in ("outcome","agent_rounds","model_handle")}
