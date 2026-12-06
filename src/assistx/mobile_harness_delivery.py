"""Read-only native answer delivery from the committed core graph records.

This reconciles trusted persisted metadata, not the underlying witness signature
or raw provider response. Never dispatch, repair, or replay a missing receipt.
"""
import hashlib
import json
import re

from .core_endpoint_harnesses import CORE_HARNESSES
from .core_physical_completion import journal_json
from .model_specific_agent_loop import PROFILES
from .mobile_harness_turns import task_payload

_QUERY = """
MATCH (t:Task {owner_idempotency_key:$key, id:$task_id})
WHERE t.owner_issuer=$issuer AND t.owner_subject=$subject
  AND t.kind='native_harness_turn' AND t.status='DONE'
CALL {
  WITH t
  MATCH (t)-[:EXECUTED_BY]->(r:AgentRun)
  WITH r LIMIT 2
  RETURN collect(r) AS runs
}
CALL {
  WITH t
  MATCH (t)-[:RELATED_MEMORY]->(m:MemoryItem)
  WITH m WHERE m.kind='outcome'
  LIMIT 2
  RETURN collect(m) AS outcomes
}
CALL {
  WITH t
  MATCH (g:TraceGroup {correlation_id:$cid})-[:FOR_TASK]->(t)
  WITH g LIMIT 2
  RETURN collect(g) AS groups
}
CALL {
  WITH t
  MATCH (g:TraceGroup {correlation_id:$cid})-[:FOR_TASK]->(t)
        , (g)-[:HAS_EVENT]->(e:TraceEvent)
  WITH e LIMIT 34
  RETURN collect(e) AS events
}
RETURN t, runs, outcomes, groups, events
LIMIT 2
"""


def _require(condition):
    if not condition:
        raise ValueError("native terminal evidence mismatch")


def _one(row, key):
    values = row[key]
    _require(isinstance(values, list) and len(values) == 1)
    return dict(values[0])


def _id(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) is not None


def _positive(value):
    return type(value) is int and value > 0


def _correlation(task_id, claim, agent_id, generation):
    return "agentloop:" + hashlib.sha256(json.dumps(
        [task_id, claim, agent_id, generation], separators=(",", ":")).encode()).hexdigest()


def _read_result(task, run, outcome, binding, agent_id):
    task_id, claim = task.get("id"), task.get("claim_id")
    _require(_id(task_id) and _id(claim) and _id(run.get("id")) and _id(outcome.get("id"))
             and task.get("status") == "DONE" and type(task.get("execution_attempt")) is int
             and task["execution_attempt"] == 1 and task.get("claimed_by") == agent_id
             and task.get("completed_by") == agent_id)
    raw = task.get("result_json")
    _require(isinstance(raw, str) and len(raw.encode()) <= 65536 and run.get("result_json") == raw)
    result = json.loads(raw)
    policy = CORE_HARNESSES[binding["alias"]]
    expected = {"model": binding["alias"], "node_id": binding["node_id"],
                "runtime_instance_id": binding["runtime_id"], "model_instance_id": binding["model_instance_id"],
                "artifact_fingerprint": binding["artifact_fingerprint"], "provider_model": policy.provider_model,
                "execution_path": "claim_bound_core_harness", "claim_id": claim,
                "projection_generation": binding["generation"]}
    _require(type(result) is dict and all(result.get(k) == v for k, v in expected.items())
             and type(result["projection_generation"]) is int)
    content, rounds = result.get("content"), result.get("harness_rounds")
    _require(isinstance(content, str) and content.strip() and len(content.encode()) <= 32768
             and hashlib.sha256(content.encode()).hexdigest() == result.get("content_sha256")
             and type(rounds) is int and 1 <= rounds <= policy.rounds
             and type(result.get("exit_code")) is int and result["exit_code"] == 0)
    revision = result.get("projection_revision")
    _require(isinstance(revision, str) and 1 <= len(revision) <= 256
             and run.get("task_id") == task_id and run.get("claim_id") == claim
             and run.get("agent") == agent_id and run.get("status") == "DONE"
             and run.get("completion_id") == f"safe-fleet/complete/{task_id}/{claim}"
             and type(run.get("projection_generation")) is int
             and run["projection_generation"] == binding["generation"]
             and run.get("projection_revision") == revision
             and isinstance(run.get("owner_approval_receipt_sha256"), str)
             and re.fullmatch(r"[0-9a-f]{64}", run["owner_approval_receipt_sha256"]) is not None
             and _positive(task.get("completed_at_ts")) and run.get("ended_at_ts") == task["completed_at_ts"])
    summary = content[:1000]
    _require(task.get("result_summary") == summary and run.get("summary") == summary
             and outcome.get("kind") == "outcome" and outcome.get("source") == agent_id
             and outcome.get("text") == summary
             and isinstance(outcome.get("metadata_json"), str)
             and len(outcome["metadata_json"].encode()) <= 70000
             and json.loads(outcome["metadata_json"]) == {"result": result, "status": "DONE"})
    return result


def _read_rounds(group, events, *, cid, task, binding, result):
    rounds = result["harness_rounds"]
    profile = binding["profile"]
    model = binding["model_instance_id"]
    _require(group.get("correlation_id") == cid and group.get("current_state") == "completed"
             and group.get("agent_loop_claim") == task["claim_id"]
             and type(group.get("agent_loop_generation")) is int
             and group["agent_loop_generation"] == binding["generation"]
             and group.get("agent_loop_model") == model and group.get("agent_loop_profile") == profile
             and _id(group.get("agent_loop_nonce")) and isinstance(events, list)
             and len(events) == 4 * rounds - 1)
    expected_stages = {}
    for number in range(1, rounds + 1):
        expected_stages[(number, "agentloop.inference.started")] = "inference_start"
        expected_stages[(number, "agentloop.inference.received")] = "inference_completed"
        if number < rounds:
            expected_stages[(number, "agentloop.tool.started")] = "tool_start"
            expected_stages[(number, "agentloop.tool.received")] = "tool_completed"
    expected_stages[(rounds, "agentloop.run.completed")] = "completed"
    seen, ids, receipts = {}, set(), []
    for value in events:
        e = dict(value)
        number, kind = e.get("agent_round"), e.get("event_type")
        _require(type(number) is int and isinstance(kind, str))
        key = (number, kind)
        _require(key in expected_stages and key not in seen
                 and e.get("event_id") == f"trace:{cid}:{number}:{expected_stages[key]}"
                 and e.get("correlation_id") == cid and e.get("source") == "model_specific_agent_loop"
                 and e.get("model_handle") == model and e.get("agent_profile") == profile
                 and _positive(e.get("ts_ms")) and e["ts_ms"] <= task["completed_at_ts"])
        seen[key] = e
        raw = e.get("agent_physical_completion_json")
        _require(e.get("agent_completion_json") is None and e.get("agent_router_request_id") is None)
        if kind != "agentloop.inference.received":
            _require(raw is None and e.get("agent_physical_execution_id") is None
                     and all(e.get(k) is None for k in ("prompt_tokens","completion_tokens","total_tokens","token_usage_source")))
            continue
        _require(isinstance(raw, str) and len(raw) <= 8192)
        evidence = json.loads(raw)
        counts = {k:e.get(k) for k in ("prompt_tokens","completion_tokens","total_tokens")}
        if all(v is None for v in counts.values()):
            _require(e.get("token_usage_source") is None)
            counts = None
        else:
            _require(e.get("token_usage_source") == "provider_reported")
        _require(journal_json(evidence, correlation_id=cid, round_number=number,
                              model_handle=model, usage=counts) == raw)
        _require(all(evidence[k] == result[k] for k in (
            "node_id","runtime_instance_id","model_instance_id","provider_model","artifact_fingerprint")))
        execution = evidence["physical_execution_id"]
        _require(e.get("agent_physical_execution_id") == execution and execution not in ids)
        ids.add(execution)
        receipts.append(counts)
    _require(set(seen) == set(expected_stages))
    timeline = []
    for n in range(1, rounds+1):
        start = seen[(n,"agentloop.inference.started")]
        receive = seen[(n,"agentloop.inference.received")]
        timeline.extend([start["ts_ms"], receive["ts_ms"]])
        if n < rounds:
            a,b = seen[(n,"agentloop.tool.started")],seen[(n,"agentloop.tool.received")]
            _require(a.get("tool") in PROFILES[profile].tools and a["tool"] == b.get("tool"))
            timeline.extend([a["ts_ms"],b["ts_ms"]])
    timeline.append(seen[(rounds,"agentloop.run.completed")]["ts_ms"])
    _require(timeline == sorted(timeline))
    usage = None if any(r is None for r in receipts) else {
        key: sum(r[key] for r in receipts) for key in ("prompt_tokens","completion_tokens","total_tokens")}
    return usage


def terminal_delivery(neo, *, task, owner, secret, agent_id):
    """Only a coherent single graph result is returned; missing evidence is HOLD."""
    try:
        payload, _ = task_payload(task, owner=owner, secret=secret, agent_id=agent_id)
        binding = payload["native_harness_turn"]["binding"]
        _require(_id(task.get("id")) and _id(task.get("claim_id")) and _positive(binding["generation"]))
        cid = _correlation(task["id"], task["claim_id"], agent_id, binding["generation"])
        with neo._session() as session:
            rows = list(session.run(_QUERY, {"key":task["owner_idempotency_key"],"task_id":task["id"],
                "issuer":owner["owner_issuer"],"subject":owner["owner_subject"],"cid":cid}))
        _require(len(rows) == 1)
        row = rows[0]
        fresh = dict(row["t"])
        checked, _ = task_payload(fresh, owner=owner, secret=secret, agent_id=agent_id)
        _require(checked == payload and fresh.get("id") == task["id"] and fresh.get("claim_id") == task["claim_id"])
        result = _read_result(fresh, _one(row,"runs"), _one(row,"outcomes"), binding, agent_id)
        usage = _read_rounds(_one(row,"groups"),row["events"],cid=cid,task=fresh,binding=binding,result=result)
        public = {"answer":result["content"],"content_sha256":result["content_sha256"],
                  "correlation_id":cid,"rounds":result["harness_rounds"],
                  "receipt_source":"graph_reconciled_witness_metadata","hardware_attested":False,
                  "usage":usage,"usage_source":"provider_reported" if usage is not None else None}
        _require(len(json.dumps(public, ensure_ascii=True).encode()) <= 60000)
        return public
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return None
