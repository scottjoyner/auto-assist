"""Durable metadata-only graph journal for one claim-bound agent loop.

Requires the existing TraceGroup.correlation_id and TraceEvent.event_id unique
constraints. This is trace custody, not a shared inference attempt authority.
An interrupted run is never automatically reopened.
"""
import re
import uuid

from .model_specific_agent_loop import PROFILES, ReportedUsage
from .core_completion_evidence import completion_journal_json

_STAGES = {
    "inference_start":"agentloop.inference.started",
    "inference_completed":"agentloop.inference.received",
    "inference_unconfirmed":"agentloop.inference.unconfirmed",
    "tool_start":"agentloop.tool.started",
    "tool_completed":"agentloop.tool.received",
    "tool_unconfirmed":"agentloop.tool.unconfirmed",
    "completed":"agentloop.run.completed",
    "publication_denied":"agentloop.run.publication_denied",
    "denied":"agentloop.run.denied",
    "invalid_result":"agentloop.run.invalid_result",
    "invalid_tool_result":"agentloop.run.invalid_tool_result",
    "tool_rejected":"agentloop.run.tool_rejected",
    "budget_exhausted":"agentloop.run.budget_exhausted",
    "repeated_tool":"agentloop.run.repeated_tool",
}

_RESERVE = """
MATCH (task:Task {id:$task_id})
SET task._stale_reap_write_lock = true
REMOVE task._stale_reap_write_lock
WITH task
WHERE coalesce(task.stale_claim_retry_hold,false)=false
  AND task.claim_id=$claim_id AND task.claimed_by=$agent_id
  AND task.lease_expires_at_ts > timestamp()
  AND toUpper(task.status) IN ['CLAIMED','RUNNING','PAUSING']
MATCH (p:FleetProjectionState {name:'canonical'})
WHERE p.generation=$projection_generation AND p.status='approved'
  AND p.expires_at_ts > timestamp()
MERGE (g:TraceGroup {correlation_id:$cid})
ON CREATE SET g.agent_loop_nonce=$nonce, g.agent_loop_claim=$claim_id,
              g.agent_loop_generation=$projection_generation, g.agent_loop_model=$model_handle,
              g.agent_loop_profile=$profile, g.current_state='running',
              g.created_at=datetime(), g.created_at_ts=timestamp()
WITH g,task WHERE g.agent_loop_nonce=$nonce
MERGE (g)-[:FOR_TASK]->(task)
SET task.agent_loop_reserved = true
RETURN g.correlation_id AS id
"""

_APPEND = """
MATCH (g:TraceGroup {correlation_id:$cid, agent_loop_nonce:$nonce})
CREATE (t:TraceEvent {event_id:$event_id, correlation_id:$cid,
    event_type:$kind, source:'model_specific_agent_loop', ts:datetime(),
    ts_ms:timestamp(), created_at:datetime(), created_at_ts:timestamp(),
    model_handle:$model_handle, agent_profile:$profile, agent_round:$round})
SET t.tool=$tool, t.prompt_tokens=$prompt, t.completion_tokens=$completion,
    t.total_tokens=$total, t.token_usage_source=$usage_source,
    t.agent_completion_json=$completion_evidence, t.agent_router_request_id=$router_request_id,
    t.agent_physical_completion_json=$physical_completion, t.agent_physical_execution_id=$physical_execution_id
CREATE (g)-[:HAS_EVENT]->(t)
SET g.updated_at=datetime(), g.updated_at_ts=timestamp()
FOREACH (_ IN CASE WHEN $terminal IS NULL THEN [] ELSE [1] END |
    SET g.current_state=$terminal)
RETURN t.event_id AS id
"""


def _write(neo_factory, statement, params, expected):
    neo = neo_factory()
    try:
        with neo._session() as session:
            result = session.run(statement, params)
            record = result.single(strict=True)
            result.consume()
        if not record or record["id"] != expected:
            raise RuntimeError("agent trace write not confirmed")
    finally:
        neo.close()


def reserve_graph_journal(neo_factory, identity):
    cid = identity.get("correlation_id")
    profile = identity.get("profile")
    if (not isinstance(cid,str) or not re.fullmatch(r"agentloop:[0-9a-f]{64}",cid)
            or profile not in PROFILES or type(identity.get("projection_generation")) is not int
            or not all(isinstance(identity.get(k),str) and 1 <= len(identity[k]) <= 256
                       for k in ("task_id","claim_id","agent_id","model_handle"))):
        raise ValueError("invalid agent journal identity")
    nonce = uuid.uuid4().hex
    params = {k:identity[k] for k in ("task_id","claim_id","agent_id","projection_generation","model_handle","profile")}
    _write(neo_factory,_RESERVE,{**params,"cid":cid,"nonce":nonce},cid)
    seen = set()
    router_ids = set()
    physical_ids = set()

    def emit(event):
        if (not isinstance(event,dict) or event.get("correlation_id") != cid
                or event.get("model_handle") != identity["model_handle"] or event.get("profile") != profile):
            raise ValueError("agent journal binding mismatch")
        stage, number = event.get("stage"),event.get("round")
        if stage not in _STAGES or type(number) is not int or not 1 <= number <= PROFILES[profile].rounds:
            raise ValueError("invalid agent trace stage")
        key = (number,stage)
        if key in seen:
            raise RuntimeError("duplicate agent trace event")
        tool = event.get("tool")
        if stage.startswith("tool_") and stage not in ("tool_rejected",):
            if tool not in PROFILES[profile].tools:
                raise ValueError("invalid trace tool")
        elif tool is not None:
            raise ValueError("unexpected trace tool")
        usage = ReportedUsage(event.get("prompt_tokens"),event.get("completion_tokens"),event.get("total_tokens"))
        accounted = stage == "inference_completed" and event.get("usage_source") == "provider_reported" and usage.valid()
        completion_json = None
        router_id = None
        if "completion_evidence" in event:
            if stage != "inference_completed":
                raise ValueError("completion evidence on noncompletion stage")
            evidence_usage = ({"prompt_tokens": usage.prompt_tokens,
                               "completion_tokens": usage.completion_tokens,
                               "total_tokens": usage.total_tokens} if accounted else None)
            completion_json = completion_journal_json(
                event["completion_evidence"], correlation_id=cid, round_number=number,
                model_handle=identity["model_handle"], usage=evidence_usage)
            router_id = event["completion_evidence"]["router_request_id"]
            if router_id in router_ids:
                raise ValueError("duplicate journal router execution identity")
        physical_json = physical_id = None
        if "physical_completion_evidence" in event:
            if stage != "inference_completed" or "completion_evidence" in event:
                raise ValueError("ambiguous physical completion namespace")
            from .core_physical_completion import journal_json
            evidence=event["physical_completion_evidence"]
            counts=dict(prompt_tokens=usage.prompt_tokens,completion_tokens=usage.completion_tokens,
                        total_tokens=usage.total_tokens) if accounted else None
            physical_json=journal_json(evidence,correlation_id=cid,round_number=number,
                                       model_handle=identity["model_handle"],usage=counts)
            physical_id=evidence["physical_execution_id"]
            if physical_id in physical_ids:
                raise ValueError("duplicate journal physical execution identity")
        event_id = f"trace:{cid}:{number}:{stage}"
        terminal = None
        if _STAGES[stage].startswith("agentloop.run."):
            terminal = stage
        elif stage.endswith("_unconfirmed"):
            terminal = "unconfirmed"
        _write(neo_factory,_APPEND,{"cid":cid,"nonce":nonce,"event_id":event_id,
                "kind":_STAGES[stage],"model_handle":identity["model_handle"],"profile":profile,
                "round":number,"tool":tool,
                "prompt":usage.prompt_tokens if accounted else None,
                "completion":usage.completion_tokens if accounted else None,
                "total":usage.total_tokens if accounted else None,
                "usage_source":"provider_reported" if accounted else None,"terminal":terminal,
                "completion_evidence":completion_json,"router_request_id":router_id,
                "physical_completion":physical_json,"physical_execution_id":physical_id},event_id)
        seen.add(key)
        if router_id is not None:
            router_ids.add(router_id)
        if physical_id is not None:
            physical_ids.add(physical_id)
    return emit
