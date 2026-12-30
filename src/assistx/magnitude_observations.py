"""Pinned Magnitude client-observed receipts, imported as historical observations only.

This boundary deliberately does not create Task, AgentRun, TraceEvent, production
claims, engineering acceptance, hardware attestation, or runtime admission.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any

SCHEMA = "strata.magnitude-client-receipt.v2"
OBSERVATION_SCHEMA = "assistx.magnitude-execution-observation.v1"
LABEL = "MagnitudeExecutionObservation"
HEX = re.compile(r"[0-9a-f]{64}")
COUNTS = ("prompt_tokens", "completion_tokens", "total_tokens")
FLAGS = (
    "content_exported",
    "production_admission",
    "hardware_execution_authenticated",
    "engineering_acceptance_verified",
)
FIELDS = frozenset(
    {
        "schema",
        "task_id",
        "attempt_id",
        "node_label",
        "model",
        "provider_response_id_sha256",
        "request_sha256",
        "stream_prefix_sha256",
        "finish_reason",
        "duration_seconds",
        *COUNTS,
        "provenance",
        *FLAGS,
        "runtime_instance",
        "receipt_id",
    }
)
MAX_EXPORT_BYTES = 2_000_000
MAX_ROWS = 1000


def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode()


def sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def digest(value: Any) -> str:
    return sha256(canonical(value))


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def _identifier(value: Any) -> bool:
    return type(value) is str and 0 < len(value) <= 1024 and bool(value.strip()) and all(ord(c) >= 32 for c in value)


def validate_receipt(row: Any) -> dict:
    if type(row) is not dict or set(row) != FIELDS:
        raise ValueError("unexpected Magnitude receipt fields")
    if row["schema"] != SCHEMA or row["provenance"] != "client_observed_stream":
        raise ValueError("unsupported receipt schema or provenance")
    if any(row[k] is not False for k in FLAGS):
        raise ValueError("client-observed receipt cannot assert authority or admission")
    for key in ("task_id", "attempt_id", "node_label", "model", "runtime_instance"):
        if not _identifier(row[key]):
            raise ValueError("invalid receipt identity")
    for key in ("provider_response_id_sha256", "request_sha256", "stream_prefix_sha256", "receipt_id"):
        if type(row[key]) is not str or not HEX.fullmatch(row[key]):
            raise ValueError("invalid receipt digest")
    if row["finish_reason"] not in ("stop", "length", "tool_calls", "content_filter"):
        raise ValueError("unqualified finish reason")
    if (
        type(row["duration_seconds"]) not in (int, float)
        or not math.isfinite(row["duration_seconds"])
        or not 0 <= row["duration_seconds"] <= 86400
    ):
        raise ValueError("invalid receipt duration")
    if any(type(row[k]) is not int or not 0 <= row[k] <= 2**53 - 1 for k in COUNTS):
        raise ValueError("invalid token counts")
    if row["prompt_tokens"] + row["completion_tokens"] != row["total_tokens"]:
        raise ValueError("token accounting mismatch")
    expected_id = digest(
        [
            row["schema"],
            row["task_id"],
            row["attempt_id"],
            row["node_label"],
            row["provider_response_id_sha256"],
            row["runtime_instance"],
        ]
    )
    if expected_id != row["receipt_id"]:
        raise ValueError("receipt identity mismatch")
    provider_key = digest([row["node_label"], row["runtime_instance"], row["provider_response_id_sha256"]])
    return {
        "observation_id": row["receipt_id"],
        "provider_receipt_key": provider_key,
        "payload_sha256": digest(row),
        "source_sha256": "",  # Set by load_export after the complete file is pinned.
        "host": row["node_label"],
        "model": row["model"],
        "runtime_instance": row["runtime_instance"],
        "finish_reason": row["finish_reason"],
        "duration_seconds": row["duration_seconds"],
        **{k: row[k] for k in COUNTS},
        "schema": OBSERVATION_SCHEMA,
        "provenance": "client_observed_stream",
        "production_admission": False,
        "production_claim": False,
        "engineering_acceptance_verified": False,
        "hardware_execution_authenticated": False,
        "content_exported": False,
    }


def import_receipt(session, receipt: dict) -> dict:
    """Durably import one authenticated outbox receipt and return its exact ack."""
    observation = validate_receipt(receipt)
    observation.pop("source_sha256", None)
    receipt_id = observation["observation_id"]
    payload_hash = digest(receipt)

    def write(tx):
        constraints = {
            tuple(r["properties"])
            for r in tx.run(
                "SHOW CONSTRAINTS YIELD type,labelsOrTypes,properties "
                "WHERE type IN ['UNIQUENESS','NODE_PROPERTY_UNIQUENESS'] "
                "AND labelsOrTypes=$labels RETURN properties",
                labels=[LABEL],
            )
        }
        if not {("observation_id",), ("provider_receipt_key",)} <= constraints:
            raise ValueError("Magnitude observation uniqueness constraints missing")
        records = list(
            tx.run(
                f"MERGE (o:{LABEL} {{provider_receipt_key:$key}}) "
                "ON CREATE SET o += $row, o.imported_at_ms=timestamp() "
                "RETURN o.observation_id AS id, properties(o) AS props",
                key=observation["provider_receipt_key"],
                row=observation,
            )
        )
        if len(records) != 1 or records[0]["id"] != receipt_id:
            raise ValueError("conflicting immutable Magnitude observation")
        actual = {
            key: value for key, value in records[0]["props"].items() if key not in {"imported_at_ms", "source_sha256"}
        }
        if actual != observation:
            raise ValueError("conflicting immutable Magnitude observation")
        imported_at = records[0]["props"].get("imported_at_ms")
        if type(imported_at) is not int or imported_at < 0:
            raise ValueError("Magnitude observation durability witness missing")
        return {"receipt_id": receipt_id, "payload_sha256": payload_hash}

    return session.execute_write(write)


def load_export(path: Path, expected_sha256: str) -> list[dict]:
    """Read and validate a pinned JSON receipt array before any graph write."""
    if type(expected_sha256) is not str or not HEX.fullmatch(expected_sha256):
        raise ValueError("source digest required")
    with Path(path).open("rb") as f:
        raw = f.read(MAX_EXPORT_BYTES + 1)
    if len(raw) > MAX_EXPORT_BYTES or sha256(raw) != expected_sha256:
        raise ValueError("source integrity or size limit")
    source = json.loads(
        raw, object_pairs_hook=_unique, parse_constant=lambda _: (_ for _ in ()).throw(ValueError("nonfinite JSON"))
    )
    if type(source) is not list or not 1 <= len(source) <= MAX_ROWS:
        raise ValueError("receipt count")
    receipts = [validate_receipt(row) for row in source]
    for key in ("observation_id", "provider_receipt_key"):
        if len({row[key] for row in receipts}) != len(receipts):
            raise ValueError("duplicate observation or provider receipt")
    attempts = [(r["task_id"], r["attempt_id"]) for r in source]
    if len(set(attempts)) != len(attempts):
        raise ValueError("conflicting task attempt")
    for row in receipts:
        row["source_sha256"] = expected_sha256
    return receipts


def import_observations(session, path: Path, expected_sha256: str) -> dict:
    """Atomic replay-safe import; requires both uniqueness constraints."""
    rows = load_export(path, expected_sha256)

    def write(tx):
        constraints = {
            tuple(r["properties"])
            for r in tx.run(
                "SHOW CONSTRAINTS YIELD type,labelsOrTypes,properties "
                "WHERE type IN ['UNIQUENESS','NODE_PROPERTY_UNIQUENESS'] "
                "AND labelsOrTypes=$labels RETURN properties",
                labels=[LABEL],
            )
        }
        if not {("observation_id",), ("provider_receipt_key",)} <= constraints:
            raise ValueError("Magnitude observation uniqueness constraints missing")
        result = list(
            tx.run(
                "UNWIND $rows AS row "
                f"MERGE (o:{LABEL} {{provider_receipt_key:row.provider_receipt_key}}) "
                "ON CREATE SET o += row, o.imported_at_ms=timestamp() "
                "RETURN o.observation_id AS id, properties(o) AS props",
                rows=rows,
            )
        )
        expected = {r["observation_id"]: canonical(r) for r in rows}
        actual = {r["id"]: canonical({k: v for k, v in r["props"].items() if k != "imported_at_ms"}) for r in result}
        if (
            len(result) != len(rows)
            or actual != expected
            or any(
                type(r["props"].get("imported_at_ms")) is not int or r["props"]["imported_at_ms"] < 0 for r in result
            )
        ):
            raise ValueError("conflicting immutable Magnitude observation")
        return {
            "observations": len(rows),
            "total_tokens": sum(r["total_tokens"] for r in rows),
            "production_admission": False,
        }

    return session.execute_write(write)


def summarize_observations(session) -> dict:
    """Historical evidence only; it is not live utilization or admission."""
    records = list(
        session.run(
            f"MATCH (o:{LABEL}) WHERE o.schema=$schema AND o.provenance='client_observed_stream' "
            "AND o.production_admission=false AND o.production_claim=false "
            "AND o.engineering_acceptance_verified=false AND o.hardware_execution_authenticated=false "
            "RETURN o.host AS host,o.model AS model,count(o) AS responses,"
            "sum(o.prompt_tokens) AS prompt_tokens,sum(o.completion_tokens) AS completion_tokens,"
            "sum(o.total_tokens) AS total_tokens ORDER BY host,model",
            schema=OBSERVATION_SCHEMA,
        )
    )
    groups = [dict(r) for r in records]
    totals = {k: sum(r[k] for r in groups) for k in ("responses", *COUNTS)}
    return {
        "schema": "assistx.magnitude-observation-summary.v1",
        "historical_only": True,
        "production_admission": False,
        "engineering_acceptance_verified": False,
        "status": "recorded" if groups else "no_imported_evidence",
        "groups": groups,
        "totals": totals,
    }
