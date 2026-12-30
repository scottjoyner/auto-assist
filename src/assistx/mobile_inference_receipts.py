"""Account-bound graph receipts for non-streaming mobile inference.

The request ID is the correlation ID. The requested handle is not proof of
actual provider residency. Completion usage is provider-reported only.
No prompts, responses, credentials or tool payloads are stored here.
"""
import re
import json
import uuid

_ID = re.compile(r"kmr:[0-9a-f]{32}")
_MODEL = re.compile(r"model:v1:[0-9a-f]{32}")
_ACCOUNT = re.compile(r"tailscale:[0-9a-f]{24}")


def valid_request_id(value):
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _validate(request_id, account_id):
    if not valid_request_id(request_id) or not isinstance(account_id, str) or not _ACCOUNT.fullmatch(account_id):
        raise ValueError("invalid mobile receipt identity")


def reported_usage(payload):
    usage = payload.get("usage") if isinstance(payload, dict) else None
    if not isinstance(usage, dict):
        return None
    prompt, completion = usage.get("prompt_tokens"), usage.get("completion_tokens")
    if any(type(n) is not int or not 0 <= n <= 1_000_000_000 for n in (prompt, completion)):
        return None
    total = prompt + completion
    if "total_tokens" in usage and (type(usage["total_tokens"]) is not int or usage["total_tokens"] != total):
        return None
    return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": total}


def valid_completion(payload):
    choices = payload.get("choices") if isinstance(payload, dict) else None
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        return False
    choice = choices[0]
    message = choice.get("message")
    return (choice.get("finish_reason") in ("stop", "length") and isinstance(message, dict)
            and message.get("role") == "assistant" and "tool_calls" not in message
            and "function_call" not in message and isinstance(message.get("content"), str)
            and bool(message["content"].strip()))


_ATTR_FIELDS = ("provider_id", "node_id", "runtime_instance_id", "model_instance_id",
                "provider_model", "artifact_fingerprint")


def validated_attribution(value, request_id, model_handle, expected_artifact=None):
    """Only preserve a bounded router observation tied to this exact request."""
    if (not isinstance(value, dict) or type(value.get("schema_version")) is not int
            or value["schema_version"] != 1
            or value.get("source") != "router_observed_direct_completion"
            or value.get("hardware_attested") is not False
            or not valid_request_id(request_id) or value.get("mobile_request_id") != request_id
            or not isinstance(model_handle, str) or not _MODEL.fullmatch(model_handle)
            or value.get("requested_model_handle") != model_handle):
        return None
    fields = {key:value.get(key) for key in _ATTR_FIELDS}
    if not all(isinstance(v, str) and 1 <= len(v) <= 256 and
               all(32 <= ord(c) < 127 for c in v) for v in fields.values()):
        return None
    if expected_artifact is not None and fields["artifact_fingerprint"].strip().lower() != expected_artifact.strip().lower():
        return None
    router_id = value.get("router_request_id")
    try:
        if not isinstance(router_id, str) or str(uuid.UUID(router_id)) != router_id:
            return None
    except ValueError:
        return None
    latency = value.get("latency_ms")
    if type(latency) is not int or not 0 <= latency <= 10_000_000_000:
        return None
    return {"schema_version":1, "source":"router_observed_direct_completion",
            "hardware_attested":False, "mobile_request_id":request_id,
            "requested_model_handle":model_handle, "router_request_id":router_id,
            "latency_ms":latency, **fields}


# Single statements: group identity and its event are committed together.
# A duplicate start or a second terminal transition returns no record.
_START = """
MERGE (g:TraceGroup {correlation_id:$cid})
ON CREATE SET g.mobile_owner=$account, g.mobile_requested_model=$model,
              g.mobile_receipt_version=1, g.mobile_receipt_state='initial',
              g.created_at=datetime(), g.created_at_ts=timestamp()
WITH g WHERE g.mobile_owner=$account AND g.mobile_requested_model=$model
             AND g.mobile_receipt_version=1 AND g.mobile_receipt_state='initial'
CREATE (t:TraceEvent {event_id:$event_id, correlation_id:$cid,
       event_type:'mobile.inference.started', source:'kipnerter_mobile',
       ts_ms:timestamp(), ts:datetime(), created_at:datetime(), created_at_ts:timestamp()})
CREATE (g)-[:HAS_EVENT]->(t)
SET g.mobile_receipt_state='running', g.current_state='running', g.updated_at=datetime(), g.updated_at_ts=timestamp()
RETURN t.event_id AS event_id
"""
_FINISH = """
MATCH (g:TraceGroup {correlation_id:$cid, mobile_owner:$account, mobile_receipt_version:1})
WHERE g.mobile_receipt_state='running' AND ($attribution_model IS NULL OR g.mobile_requested_model=$attribution_model)
CREATE (t:TraceEvent {event_id:$event_id, correlation_id:$cid, event_type:$kind,
       source:'kipnerter_mobile', ts_ms:timestamp(), ts:datetime(),
       created_at:datetime(), created_at_ts:timestamp()})
SET t.prompt_tokens=$prompt, t.completion_tokens=$completion, t.total_tokens=$total,
    t.token_usage_source=$usage_source, t.mobile_execution_json=$attribution
CREATE (g)-[:HAS_EVENT]->(t)
SET g.mobile_receipt_state=$state, g.current_state=$state, g.updated_at=datetime(), g.updated_at_ts=timestamp()
RETURN t.event_id AS event_id
"""
_READ = """
MATCH (g:TraceGroup {correlation_id:$cid, mobile_owner:$account, mobile_receipt_version:1})
MATCH (g)-[:HAS_EVENT]->(t:TraceEvent)
WHERE t.source='kipnerter_mobile' AND t.event_type IN
    ['mobile.inference.started','mobile.inference.completed','mobile.inference.unconfirmed']
RETURN g.mobile_requested_model AS model_handle, t.event_type AS event_type,
       t.ts_ms AS ts_ms, t.prompt_tokens AS prompt_tokens,
       t.completion_tokens AS completion_tokens, t.total_tokens AS total_tokens,
       t.mobile_execution_json AS attribution
ORDER BY t.ts_ms ASC, t.event_type DESC LIMIT 3
"""


def _write(query, params):
    from .neo4j_client import Neo4jClient
    neo = Neo4jClient()
    try:
        with neo._session() as session:
            result = session.run(query, params)
            record = result.single()
            result.consume()
        if not record or record["event_id"] != params["event_id"]:
            raise RuntimeError("receipt transition not committed")
    finally:
        neo.close()


def start(request_id, account_id, model_handle):
    _validate(request_id, account_id)
    if not isinstance(model_handle, str) or not _MODEL.fullmatch(model_handle):
        raise ValueError("invalid model handle")
    _write(_START, {"cid":request_id, "account":account_id, "model":model_handle,
                    "event_id":f"trace:{request_id}:mobile-start"})


def finish(request_id, account_id, payload=None, *, attribution=None):
    _validate(request_id, account_id)
    completed = valid_completion(payload)
    usage = reported_usage(payload) if completed else None
    observed = validated_attribution(attribution, request_id, attribution.get("requested_model_handle")) if completed and isinstance(attribution, dict) else None
    _write(_FINISH, {"cid":request_id, "account":account_id,
                     "event_id":f"trace:{request_id}:mobile-terminal",
                     "kind":"mobile.inference.completed" if completed else "mobile.inference.unconfirmed",
                     "state":"completed" if completed else "mobile_unconfirmed",
                     "prompt":usage["prompt_tokens"] if usage else None,
                     "completion":usage["completion_tokens"] if usage else None,
                     "total":usage["total_tokens"] if usage else None,
                     "usage_source":"provider_reported" if usage else None,
                     "attribution":json.dumps(observed, separators=(",",":")) if observed else None,
                     "attribution_model":observed["requested_model_handle"] if observed else None})
    return "completed" if completed else "unconfirmed"


def project_receipt(rows, request_id, account_id):
    _validate(request_id, account_id)
    if not rows:
        return None
    if len(rows) > 2:
        raise ValueError("ambiguous receipt")
    model = rows[0].get("model_handle")
    if not isinstance(model, str) or not _MODEL.fullmatch(model):
        raise ValueError("invalid requested model")
    by_type = {}
    for row in rows:
        kind, stamp = row.get("event_type"), row.get("ts_ms")
        if (row.get("model_handle") != model or kind not in
            ("mobile.inference.started","mobile.inference.completed","mobile.inference.unconfirmed")
            or kind in by_type or type(stamp) is not int or not 0 <= stamp <= 10_000_000_000_000):
            raise ValueError("invalid receipt event")
        by_type[kind] = row
    initial = by_type.get("mobile.inference.started")
    if initial is None:
        raise ValueError("missing start receipt")
    terminal = next((row for kind, row in by_type.items() if kind != "mobile.inference.started"), None)
    if terminal and terminal["ts_ms"] < initial["ts_ms"]:
        raise ValueError("terminal precedes start")
    state = "started" if terminal is None else ("completed" if terminal["event_type"].endswith(".completed") else "unconfirmed")
    usage = reported_usage({"usage": terminal}) if state == "completed" else None
    observed = None
    if state == "completed" and isinstance(terminal.get("attribution"), str) and len(terminal["attribution"]) <= 8192:
        try:
            observed = validated_attribution(json.loads(terminal["attribution"]), request_id, model)
        except (ValueError, RecursionError):
            pass
    events = [{"event_type": initial["event_type"], "ts_ms": initial["ts_ms"]}]
    if terminal:
        events.append({"event_type": terminal["event_type"], "ts_ms": terminal["ts_ms"]})
    return {"schema_version":1, "source":"assistx_mobile_inference_receipt",
            "scope":"account", "account_id":account_id, "request_id":request_id,
            "requested_model_handle":model, "state":state, "events":events,
            "usage":usage, "usage_source":"provider_reported" if usage else None,
            "execution_attribution":observed}


def read(request_id, account_id):
    _validate(request_id, account_id)
    from .neo4j_client import Neo4jClient
    neo = Neo4jClient()
    try:
        with neo._session() as session:
            rows = [dict(row) for row in session.run(_READ, {"cid":request_id,"account":account_id})]
    finally:
        neo.close()
    return project_receipt(rows, request_id, account_id)
