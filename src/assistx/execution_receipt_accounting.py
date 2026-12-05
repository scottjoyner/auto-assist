"""Bounded accounting over independently authorized, selected graph projections.

This pure reducer is NOT an authorization check, graph scan, dispatch grant or
fleet-wide measurement. The caller supplies trusted selection identities, not
identities copied from an untrusted response. No account IDs, request IDs,
raw prompts, responses or digests are returned in the aggregate.
"""
from collections import defaultdict
import re

from .core_completion_evidence import completion_journal_json
from .mobile_inference_receipts import valid_request_id, validated_attribution

_ACCOUNT = re.compile(r"tailscale:[0-9a-f]{24}")
_LOOP = re.compile(r"agentloop:[0-9a-f]{64}")
_MODEL = re.compile(r"model:v1:[0-9a-f]{32}")
_PROFILE_LIMITS = {"lfm3": 2, "inkling": 4, "qwen": 6, "ornith": 4, "omni": 2, "omni_text": 2}
_KINDS = frozenset({"agentloop.inference.started", "agentloop.inference.received", "agentloop.inference.unconfirmed",
    "agentloop.tool.started", "agentloop.tool.received", "agentloop.tool.unconfirmed",
    "agentloop.run.completed", "agentloop.run.publication_denied", "agentloop.run.denied",
    "agentloop.run.invalid_result", "agentloop.run.invalid_tool_result", "agentloop.run.tool_rejected",
    "agentloop.run.budget_exhausted", "agentloop.run.repeated_tool"})
_BINDING = ("node_id", "runtime_instance_id", "model_instance_id", "provider_model", "artifact_fingerprint")
_USAGE = ("prompt_tokens", "completion_tokens", "total_tokens")
MAX_SELECTIONS = 64


def _require(condition):
    if not condition:
        raise ValueError("invalid or incomplete accounting selection")


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _number(value, ceiling):
    return type(value) is int and 0 <= value <= ceiling


def _usage(value, source):
    if value is None:
        _require(source is None)
        return None
    _require(type(value) is dict and set(value) == set(_USAGE) and source == "provider_reported")
    a, b, c = (value[k] for k in _USAGE)
    _require(_number(a, 10**9) and _number(b, 10**9) and type(c) is int and c == a+b)
    return (a, b, c)


def _envelope(raw, account, scope, source):
    _require(type(raw) is dict and _matches(_ACCOUNT, account)
             and raw.get("account_id") == account and raw.get("scope") == scope
             and raw.get("source") == source and type(raw.get("schema_version")) is int
             and raw["schema_version"] == 1)


def _mobile(account, request, raw):
    _envelope(raw, account, "account", "assistx_mobile_inference_receipt")
    model = raw.get("requested_model_handle")
    _require(valid_request_id(request) and raw.get("request_id") == request and _matches(_MODEL, model))
    state = raw.get("state")
    _require(state in ("started", "completed", "unconfirmed"))
    events = raw.get("events")
    kinds = ["mobile.inference.started"]
    if state != "started":
        kinds.append("mobile.inference." + ("completed" if state == "completed" else "unconfirmed"))
    _require(type(events) is list and len(events) == len(kinds))
    previous = -1
    for event, kind in zip(events, kinds):
        _require(type(event) is dict and event.get("event_type") == kind
                 and _number(event.get("ts_ms"), 10**13) and event["ts_ms"] >= previous)
        previous = event["ts_ms"]
    usage = _usage(raw.get("usage"), raw.get("usage_source"))
    attribution = raw.get("execution_attribution")
    if state != "completed":
        _require(usage is None and attribution is None)
        return []
    if attribution is None:
        return [None]
    safe = validated_attribution(attribution, request, model)
    _require(safe is not None and safe == attribution)
    # Keep source-specific identity to distinguish aliases in one source lane.
    return [(safe["router_request_id"], "mobile", (account, request),
             tuple(safe[k] for k in _BINDING), usage, safe["provider_id"], safe["latency_ms"])]


def _specialist(account, correlation, raw):
    _envelope(raw, account, "fleet_operator", "assistx_trace_index")
    _require(_matches(_LOOP, correlation) and raw.get("correlation_id") == correlation
             and raw.get("truncated") is False)
    events = raw.get("events")
    _require(type(events) is list and len(events) <= 100)
    stages, starts, completions, unconfirmed = set(), {}, {}, {}
    binding, previous = None, -1
    for event in events:
        _require(type(event) is dict and _number(event.get("ts_ms"), 10**13)
                 and event["ts_ms"] >= previous and isinstance(event.get("event_type"), str))
        previous = event["ts_ms"]
        kind = event["event_type"]
        if not kind.startswith("agentloop."):
            _require("agent_loop" not in event)
            continue
        loop = event.get("agent_loop")
        _require(kind in _KINDS and type(loop) is dict)
        profile, model, rnd = (loop.get(k) for k in ("profile", "model_handle", "round"))
        _require(isinstance(profile, str) and profile in _PROFILE_LIMITS
                 and isinstance(model, str) and 1 <= len(model) <= 256
                 and all(32 <= ord(c) < 127 for c in model)
                 and _number(rnd, _PROFILE_LIMITS[profile]) and rnd > 0)
        if binding is None:
            binding = (profile, model)
        _require(binding == (profile, model) and (rnd, kind) not in stages)
        stages.add((rnd, kind))
        if kind == "agentloop.inference.started":
            starts[rnd] = event["ts_ms"]
        elif kind == "agentloop.inference.received":
            completions[rnd] = (event["ts_ms"], loop)
        elif kind == "agentloop.inference.unconfirmed":
            unconfirmed[rnd] = event["ts_ms"]
        if kind != "agentloop.inference.received":
            _require("completion_evidence" not in loop and "usage" not in loop and "usage_source" not in loop)
    _require(binding is not None and all(r in starts and starts[r] <= stamp for r, stamp in unconfirmed.items()))
    observations = []
    for rnd, (stamp, loop) in sorted(completions.items()):
        _require(rnd in starts and starts[rnd] <= stamp and rnd not in unconfirmed)
        usage = _usage(loop.get("usage"), loop.get("usage_source"))
        evidence = loop.get("completion_evidence")
        if evidence is None:
            observations.append(None)
            continue
        usage_dict = dict(zip(_USAGE, usage)) if usage is not None else None
        completion_journal_json(evidence, correlation_id=correlation, round_number=rnd,
                                model_handle=loop["model_handle"], usage=usage_dict)
        observations.append((evidence["router_request_id"], "specialist", (correlation, rnd),
                             tuple(evidence[k] for k in _BINDING), usage, evidence["response_sha256"], None))
    return observations


def reconcile_selected_executions(*, mobile=(), specialist=()):
    """Count matching router identities once within a bounded selected batch.

    Each selection is (independently authorized account, requested ID, projection).
    Unknown or malformed selections fail closed. Exact same-lane duplicates
    collapse; a same-lane alias or disagreement in common binding/counts withholds
    the entire router bucket. An unattributed completion is never counted.
    Distinct router UUIDs are not independent physical hardware attestations.
    """
    _require(type(mobile) in (tuple, list) and type(specialist) in (tuple, list)
             and len(mobile) + len(specialist) <= MAX_SELECTIONS)
    buckets = defaultdict(set)
    logical_ids = defaultdict(set)
    observations = unattributed = 0
    for selections, reader in ((mobile, _mobile), (specialist, _specialist)):
        for selection in selections:
            _require(type(selection) in (tuple, list) and len(selection) == 3)
            for row in reader(*selection):
                observations += 1
                if row is None:
                    unattributed += 1
                else:
                    buckets[row[0]].add(row)
                    logical_ids[(row[1], row[2])].add(row[0])
    groups = defaultdict(lambda: [0, 0, 0])
    conflict = missing = counted = 0
    ambiguous_ids = {router for ids in logical_ids.values() if len(ids) > 1 for router in ids}
    for router, rows in buckets.items():
        if (router in ambiguous_ids or len({r[3] for r in rows}) != 1 or len({r[4] for r in rows}) != 1
                or any(sum(r[1] == lane for r in rows) > 1 for lane in ("mobile", "specialist"))):
            conflict += 1
            continue
        row = next(iter(rows))
        if row[4] is None:
            missing += 1
            continue
        counted += 1
        target = groups[row[3]]
        target[0] += 1
        target[1] += row[4][0]
        target[2] += row[4][1]
    result = []
    for binding, (n, prompt, completion) in sorted(groups.items()):
        result.append({**dict(zip(_BINDING, binding)), "executions": n,
                       "prompt_tokens": prompt, "completion_tokens": completion,
                       "total_tokens": prompt+completion})
    prompt = sum(r["prompt_tokens"] for r in result)
    completion = sum(r["completion_tokens"] for r in result)
    return {"scope": "selected_receipt_batch", "hardware_attested": False,
            "selected_projections": len(mobile)+len(specialist), "completion_observations": observations,
            "unattributed_observations": unattributed, "unique_router_ids": len(buckets),
            "counted_executions": counted, "conflicting_router_ids": conflict,
            "missing_usage_router_ids": missing,
            "duplicate_attributed_observations": observations-unattributed-len(buckets),
            "prompt_tokens": prompt if counted else None, "completion_tokens": completion if counted else None,
            "total_tokens": prompt+completion if counted else None, "groups": result}
