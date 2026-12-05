"""Authorized selected-batch accounting read composition.

No arbitrary graph scan or client-supplied account. The route checks operator
scope and receipt enablement before calling this module and before publication.
One bounded query observation is not Neo4j snapshot isolation or fleet coverage.
"""
from collections import defaultdict
import re

from .execution_receipt_accounting import MAX_SELECTIONS, reconcile_selected_executions
from .mobile_inference_receipts import valid_request_id, project_receipt
from .mobile_trace_projection import project_events

_ACCOUNT = re.compile(r"tailscale:[0-9a-f]{24}")
_LOOP = re.compile(r"agentloop:[0-9a-f]{64}")
_MAX_ROWS = 101

# Selection IDs are parameters; mobile ownership is constrained inside MATCH
# before collecting any event. No raw prompts, replies, task payloads or secrets.
_READ = """
UNWIND $selections AS selection
CALL {
    WITH selection
    MATCH (g:TraceGroup {correlation_id:selection.id})
    WHERE selection.lane = 'specialist' OR
          (g.mobile_owner = $account AND g.mobile_receipt_version = 1)
    MATCH (g)-[:HAS_EVENT]->(t:TraceEvent)
    WHERE selection.lane = 'specialist' OR
          (t.source = 'kipnerter_mobile' AND t.event_type IN
          ['mobile.inference.started','mobile.inference.completed','mobile.inference.unconfirmed'])
    RETURN g.mobile_requested_model AS model_handle_mobile,
           t.model_handle AS model_handle, t.correlation_id AS event_correlation_id,
           t.event_type AS event_type, t.ts_ms AS ts_ms, t.source AS source,
           t.agent_profile AS agent_profile, t.agent_round AS agent_round, t.tool AS tool,
           t.prompt_tokens AS prompt_tokens, t.completion_tokens AS completion_tokens,
           t.total_tokens AS total_tokens, t.token_usage_source AS usage_source,
           CASE WHEN size(t.mobile_execution_json) <= 8192 THEN t.mobile_execution_json ELSE null END AS attribution,
           t.mobile_execution_json IS NOT NULL AS attribution_present,
           CASE WHEN size(t.agent_completion_json) <= 8192 THEN t.agent_completion_json ELSE null END AS completion_json,
           t.agent_completion_json IS NOT NULL AS completion_present,
           t.agent_router_request_id AS router_request_id,
           CASE WHEN size(t.agent_physical_completion_json) <= 8192 THEN t.agent_physical_completion_json ELSE null END AS physical_completion_json,
           t.agent_physical_completion_json IS NOT NULL AS physical_completion_present,
           t.agent_physical_execution_id AS physical_execution_id
    ORDER BY ts_ms ASC, event_type ASC LIMIT 101
}
RETURN selection.lane AS lane, selection.id AS selected_id,
       model_handle_mobile, model_handle, event_correlation_id, event_type,
       ts_ms, source, agent_profile, agent_round, tool, prompt_tokens, completion_tokens,
       total_tokens, usage_source, attribution, attribution_present, completion_json,
       completion_present, router_request_id, physical_completion_json, physical_completion_present, physical_execution_id
ORDER BY lane, selected_id, ts_ms, event_type
"""


def _require(ok):
    if not ok:
        raise ValueError("invalid or incomplete accounting selection")


def _validate_ids(mobile, specialist):
    _require(type(mobile) in (tuple, list) and type(specialist) in (tuple, list)
             and 1 <= len(mobile) + len(specialist) <= MAX_SELECTIONS)
    _require(all(valid_request_id(v) for v in mobile)
             and all(isinstance(v, str) and _LOOP.fullmatch(v) for v in specialist))
    _require(len(set(mobile)) == len(mobile) and len(set(specialist)) == len(specialist))


def parse_selection(mobile_ids, specialist_ids):
    _require(isinstance(mobile_ids, str) and isinstance(specialist_ids, str)
             and len(mobile_ids) <= 64*37 and len(specialist_ids) <= 64*75)
    mobile = tuple(mobile_ids.split(",")) if mobile_ids else ()
    specialist = tuple(specialist_ids.split(",")) if specialist_ids else ()
    _validate_ids(mobile, specialist)
    return mobile, specialist


def reconcile_rows(account, mobile, specialist, records):
    _require(isinstance(account, str) and _ACCOUNT.fullmatch(account))
    _validate_ids(mobile, specialist)
    expected = {(lane, cid) for lane, ids in (("mobile", mobile), ("specialist", specialist)) for cid in ids}
    grouped = defaultdict(list)
    for row in records:
        _require(type(row) is dict and isinstance(row.get("lane"), str)
                 and isinstance(row.get("selected_id"), str))
        key = (row["lane"], row["selected_id"])
        _require(key in expected and row.get("event_correlation_id") == key[1])
        grouped[key].append(row)
        _require(len(grouped[key]) <= _MAX_ROWS)
    _require(set(grouped) == expected)
    mobile_projections, specialist_projections = [], []
    for (lane, cid), rows in sorted(grouped.items()):
        if lane == "mobile":
            _require(len(rows) <= 2 and all(r.get("source") == "kipnerter_mobile" for r in rows))
            projection = project_receipt([{**r, "model_handle":r.get("model_handle_mobile")} for r in rows], cid, account)
            _require(projection is not None)
            # Persisted but invalid attribution is not a legacy missing receipt.
            # Fail the batch rather than count an aliased UUID elsewhere.
            if any(r.get("attribution_present") for r in rows):
                _require(projection.get("execution_attribution") is not None
                         and sum(bool(r.get("attribution_present")) for r in rows) == 1
                         and all(not r.get("attribution_present") or r["event_type"] == "mobile.inference.completed" for r in rows))
            for r in rows:
                if any(r.get(k) is not None for k in ("prompt_tokens","completion_tokens","total_tokens","usage_source")):
                    _require(r["event_type"] == "mobile.inference.completed"
                             and r.get("usage_source") == "provider_reported"
                             and projection.get("usage") is not None)
            mobile_projections.append((account, cid, projection))
        else:
            _require(len(rows) <= 100)
            events = project_events(rows, cid)
            _require(len(events) == len(rows))
            for raw, event in zip(rows, events):
                if raw.get("completion_present") or raw.get("router_request_id") is not None:
                    _require(event.get("agent_loop", {}).get("completion_evidence") is not None)
                if raw.get("physical_completion_present") or raw.get("physical_execution_id") is not None:
                    _require(event.get("agent_loop", {}).get("physical_completion_evidence") is not None)
            specialist_projections.append((account, cid, {
                "schema_version":1, "source":"assistx_trace_index", "scope":"fleet_operator",
                "account_id":account, "correlation_id":cid, "truncated":False, "events":events}))
    return reconcile_selected_executions(mobile=mobile_projections, specialist=specialist_projections)


def read_selected(account, mobile, specialist):
    _require(isinstance(account, str) and _ACCOUNT.fullmatch(account))
    _validate_ids(mobile, specialist)
    from neo4j import Query
    from .neo4j_client import Neo4jClient
    selections = [{"lane":lane,"id":cid} for lane, ids in (("mobile", mobile), ("specialist", specialist)) for cid in ids]
    neo = Neo4jClient()
    try:
        with neo._session() as session:
            records = [dict(row) for row in session.run(Query(_READ, timeout=5.0),
                       {"account":account,"selections":selections})]
    finally:
        neo.close()
    return reconcile_rows(account, mobile, specialist, records)
