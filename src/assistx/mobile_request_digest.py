"""Canonical mobile inference wire identity shared by AssistX and Auto-Router.

Version 1 binds the complete supported chat payload before router middleware
injects execution lineage. It is not an admission or spend authority.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any

WIRE_FIELDS = frozenset({"model", "messages", "temperature", "max_tokens", "stream",
                         "local_only", "allow_cloud", "metadata"})
_META_FIELDS = frozenset({"assistx_source", "privacy", "local_only",
                          "assistx_mobile_model_handle", "assistx_artifact_fingerprint",
                          "assistx_mobile_request_id"})


def mobile_request_digest(payload: dict[str, Any]) -> str:
    if type(payload) is not dict or set(payload) != WIRE_FIELDS:
        raise ValueError("invalid mobile wire fields")
    if (payload["model"] != "auto/local" or payload["local_only"] is not True
            or payload["allow_cloud"] is not False or type(payload["stream"]) is not bool
            or type(payload["max_tokens"]) is not int or not 1 <= payload["max_tokens"] <= 32768
            or type(payload["temperature"]) not in (int, float)
            or not math.isfinite(payload["temperature"]) or not 0 <= payload["temperature"] <= 2):
        raise ValueError("invalid mobile generation controls")
    messages = payload["messages"]
    if type(messages) is not list or not 1 <= len(messages) <= 80:
        raise ValueError("invalid mobile messages")
    for message in messages:
        if (type(message) is not dict or set(message) != {"role", "content"}
                or message["role"] not in ("system", "user", "assistant", "tool")
                or type(message["content"]) is not str or not 1 <= len(message["content"]) <= 64000):
            raise ValueError("invalid mobile message")
    meta = payload["metadata"]
    if type(meta) is not dict or set(meta) != _META_FIELDS:
        raise ValueError("invalid mobile metadata fields")
    if (meta["assistx_source"] is not True or meta["privacy"] != "local_only"
            or meta["local_only"] is not True
            or not isinstance(meta["assistx_mobile_model_handle"], str)
            or not re.fullmatch(r"model:v1:[0-9a-f]{32}", meta["assistx_mobile_model_handle"])
            or not isinstance(meta["assistx_artifact_fingerprint"], str)
            or not 1 <= len(meta["assistx_artifact_fingerprint"].strip()) <= 256
            or not isinstance(meta["assistx_mobile_request_id"], str)
            or not re.fullmatch(r"kmr:[0-9a-f]{32}", meta["assistx_mobile_request_id"])):
        raise ValueError("invalid mobile identity metadata")
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                           ensure_ascii=False, allow_nan=False).encode("utf-8")
    return hashlib.sha256(b"assistx-mobile-inference-wire-v1\0" + canonical).hexdigest()
