"""Terminal evidence from a trusted, independently qualified core broker.

A receipt is an observation, not a lease, admission decision, signature,
or hardware attestation. A plain provider payload carries no router identity.
Do not extract receipt identity from arbitrary provider JSON or synthesize it
from a projected endpoint. The composition must authenticate its broker.
"""
from dataclasses import dataclass
import hashlib
import json
import re
import uuid

from .model_specific_agent_loop import ReportedUsage


@dataclass(frozen=True)
class BrokerCompletion:
    payload: dict
    router_request_id: str
    correlation_id: str
    round: int
    node_id: str
    runtime_instance_id: str
    model_instance_id: str
    provider_model: str
    artifact_fingerprint: str
    response_sha256: str


def response_digest(payload):
    if type(payload) is not dict:
        raise ValueError("completion payload required")
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False,
                     separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(raw) > 2 * 1024 * 1024:
        raise ValueError("completion payload too large")
    return hashlib.sha256(raw).hexdigest()


def validate_broker_completion(value, endpoint, correlation_id, round_number):
    if type(value) is not BrokerCompletion:
        raise ValueError("typed broker completion required")
    if (not isinstance(correlation_id, str)
            or not re.fullmatch(r"agentloop:[0-9a-f]{64}", correlation_id)
            or value.correlation_id != correlation_id
            or type(round_number) is not int or not 1 <= round_number <= endpoint.policy.rounds
            or type(value.round) is not int or value.round != round_number):
        raise ValueError("completion round binding mismatch")
    try:
        if not isinstance(value.router_request_id, str) or str(uuid.UUID(value.router_request_id)) != value.router_request_id:
            raise ValueError("invalid router execution identity")
    except (ValueError, AttributeError, TypeError):
        raise ValueError("invalid router execution identity") from None
    expected = {
        "node_id": endpoint.policy.node_id,
        "runtime_instance_id": endpoint.runtime_id,
        "model_instance_id": endpoint.model_instance_id,
        "provider_model": endpoint.policy.provider_model,
        "artifact_fingerprint": endpoint.artifact_fingerprint,
    }
    if any(getattr(value, key) != item or not isinstance(item, str)
           or not 1 <= len(item) <= 256 or any(not 32 <= ord(c) < 127 for c in item)
           for key, item in expected.items()):
        raise ValueError("completion physical binding mismatch")
    # Detach the accepted payload from the broker's mutable object.
    if response_digest(value.payload) != value.response_sha256:
        raise ValueError("completion payload digest mismatch")
    payload = json.loads(json.dumps(value.payload, ensure_ascii=False, allow_nan=False))
    if response_digest(payload) != value.response_sha256:
        raise ValueError("completion payload changed")
    choices = payload.get("choices")
    if (payload.get("model") != expected["provider_model"] or not isinstance(choices, list)
            or len(choices) != 1 or not isinstance(choices[0], dict)
            or choices[0].get("finish_reason") != "stop"):
        raise ValueError("nonterminal or mismatched completion")
    raw_usage = payload.get("usage")
    usage = None
    if isinstance(raw_usage, dict):
        candidate = ReportedUsage(raw_usage.get("prompt_tokens"), raw_usage.get("completion_tokens"),
                                  raw_usage.get("total_tokens"))
        if candidate.valid():
            usage = {"prompt_tokens": candidate.prompt_tokens,
                     "completion_tokens": candidate.completion_tokens,
                     "total_tokens": candidate.total_tokens}
    return payload, {
        "schema_version": 1, "source": "trusted_broker_reported_completion",
        "hardware_attested": False, "correlation_id": correlation_id, "round": round_number,
        "router_request_id": value.router_request_id, "response_sha256": value.response_sha256,
        **expected, "usage": usage, "usage_source": "provider_reported" if usage is not None else None,
    }
