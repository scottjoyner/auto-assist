"""Metadata-only bridge for an independently witnessed physical completion.

Physical execution IDs are not router UUIDs. Never convert or equate the two,
or count these receipts in router-ID aggregates without a verified mapping.
"""
from dataclasses import dataclass
import hashlib
import json
import re

from .model_specific_agent_loop import ReportedUsage

_HEX32 = re.compile(r"[0-9a-f]{32}")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_CID = re.compile(r"agentloop:[0-9a-f]{64}")
_BINDINGS = ("node_id", "runtime_instance_id", "model_instance_id", "provider_model", "artifact_fingerprint")


def _require(value):
    if not value:
        raise ValueError("invalid witnessed physical completion")


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _canonical(value):
    return json.dumps(value,sort_keys=True,separators=(",",":"),ensure_ascii=True,allow_nan=False)


def payload_digest(payload):
    _require(type(payload) is dict)
    raw = _canonical(payload).encode("ascii")
    _require(len(raw) <= 2*1024*1024)
    return hashlib.sha256(raw).hexdigest()


def provider_usage(payload):
    raw = payload.get("usage")
    if isinstance(raw,dict):
        usage = ReportedUsage(raw.get("prompt_tokens"),raw.get("completion_tokens"),raw.get("total_tokens"))
        if usage.valid():
            return dict(prompt_tokens=usage.prompt_tokens,completion_tokens=usage.completion_tokens,total_tokens=usage.total_tokens)
    return None


@dataclass(frozen=True)
class PhysicalCompletion:
    payload: dict
    evidence: dict


def journal_json(evidence, *, correlation_id, round_number, model_handle, usage):
    fields = {"schema_version","source","hardware_attested","physical_execution_id","correlation_id","round",
              "raw_response_sha256","payload_sha256","witness_generation","witness_root_sha256","usage","usage_source",*_BINDINGS}
    _require(type(evidence) is dict and set(evidence)==fields
             and type(evidence["schema_version"]) is int and evidence["schema_version"]==1
             and evidence["source"]=="witnessed_physical_completion" and evidence["hardware_attested"] is False
             and _matches(_CID,correlation_id) and evidence["correlation_id"]==correlation_id
             and type(round_number) is int and 1<=round_number<=6
             and type(evidence["round"]) is int and evidence["round"]==round_number
             and evidence["model_instance_id"]==model_handle
             and _matches(_HEX32,evidence["physical_execution_id"])
             and all(_matches(_HEX64,evidence[k]) for k in ("raw_response_sha256","payload_sha256","witness_root_sha256"))
             and type(evidence["witness_generation"]) is int and 1<=evidence["witness_generation"]<=2**63-1
             and all(isinstance(evidence[k],str) and 1<=len(evidence[k])<=256
                     and all(32<=ord(c)<127 for c in evidence[k]) for k in _BINDINGS))
    reported = evidence["usage"]
    if reported is None:
        _require(usage is None and evidence["usage_source"] is None)
    else:
        _require(type(reported) is dict and set(reported)=={"prompt_tokens","completion_tokens","total_tokens"}
                 and ReportedUsage(**reported).valid() and reported==usage
                 and evidence["usage_source"]=="provider_reported")
    raw = _canonical(evidence)
    _require(len(raw)<=8192)
    return raw


def from_verified_terminal(payload, endpoint, attempt, terminal, receipt):
    """Called only after the physical effect independently verifies and releases.
    The witness root is an integrity reference, not a fresh signature check here.
    """
    _require(receipt.durable is True and receipt.execution_id==terminal.execution_id
             and receipt.response_sha256==terminal.response_sha256
             and terminal.runtime_id==endpoint.runtime_id
             and terminal.artifact_fingerprint==endpoint.artifact_fingerprint
             and terminal.terminal is True and terminal.finish_reason=="stop")
    usage = provider_usage(payload)
    evidence = dict(schema_version=1,source="witnessed_physical_completion",hardware_attested=False,
        physical_execution_id=terminal.execution_id,correlation_id=attempt.correlation_id,round=attempt.round,
        raw_response_sha256=terminal.response_sha256,payload_sha256=payload_digest(payload),
        witness_generation=receipt.witness_generation,witness_root_sha256=receipt.witness_root_sha256,
        node_id=endpoint.policy.node_id,runtime_instance_id=endpoint.runtime_id,
        model_instance_id=endpoint.model_instance_id,provider_model=endpoint.policy.provider_model,
        artifact_fingerprint=endpoint.artifact_fingerprint,usage=usage,
        usage_source="provider_reported" if usage is not None else None)
    journal_json(evidence,correlation_id=attempt.correlation_id,round_number=attempt.round,
                 model_handle=endpoint.model_instance_id,usage=usage)
    return PhysicalCompletion(payload,evidence)


def validate_completion(value,endpoint,correlation_id,round_number):
    _require(type(value) is PhysicalCompletion)
    # Detach the payload and the metadata before decoding or publication.
    payload=json.loads(_canonical(value.payload))
    evidence=json.loads(_canonical(value.evidence))
    _require(evidence.get("payload_sha256")==payload_digest(payload)
             and payload.get("model")==endpoint.policy.provider_model)
    expected=(endpoint.policy.node_id,endpoint.runtime_id,endpoint.model_instance_id,
              endpoint.policy.provider_model,endpoint.artifact_fingerprint)
    _require(tuple(evidence.get(k) for k in _BINDINGS)==expected)
    journal_json(evidence,correlation_id=correlation_id,round_number=round_number,
                 model_handle=endpoint.model_instance_id,usage=provider_usage(payload))
    return payload,evidence
