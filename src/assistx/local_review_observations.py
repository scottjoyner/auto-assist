"""Import local review evidence independently of admitted inference or task outcomes."""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

SCHEMA = "assistx.local-review-observation.v1"
EXPORT = "assistx.local-review-export.v1"
LABEL = "LocalReviewObservation"
HEX = re.compile(r"[0-9a-f]{64}")
FIELDS = frozenset({
    "schema", "source", "host", "job_id", "response_sha256", "provider_response_id",
    "model", "source_file", "source_revision", "source_sha256", "finish_reason",
    "prompt_tokens", "completion_tokens", "total_tokens", "reasoning_tokens",
    "queue_state", "duration_seconds", "peak_temperature_mC", "observation_id",
    "production_claim", "production_admission", "engineering_acceptance_verified",
})
MAX_EXPORT_BYTES = 16_000_000
COUNTS = ("prompt_tokens", "completion_tokens", "total_tokens")
FLAGS = ("production_claim", "production_admission", "engineering_acceptance_verified")


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _sha(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def validate_row(row):
    if not isinstance(row, dict) or set(row) != FIELDS:
        raise ValueError("unexpected observation fields")
    if row["schema"] != SCHEMA or row["source"] != "persistent-local-review":
        raise ValueError("unsupported evidence source")
    if any(row[k] is not False for k in FLAGS):
        raise ValueError("local evidence must not assert admission or acceptance")
    for k in ("host", "model", "provider_response_id", "source_file"):
        if not isinstance(row[k], str) or not row[k].strip() or len(row[k]) > 1024 or any(ord(c) < 32 for c in row[k]):
            raise ValueError("invalid observation identity")
    for k in ("job_id", "response_sha256", "source_sha256", "observation_id"):
        if not isinstance(row[k], str) or not HEX.fullmatch(row[k]):
            raise ValueError("invalid evidence digest")
    expected = _sha(("\0".join(("local-review-v1", row["host"], row["job_id"],
                                row["response_sha256"]))).encode())
    if expected != row["observation_id"]:
        raise ValueError("observation identity mismatch")
    if any(type(row[k]) is not int or not 0 <= row[k] <= 2**31-1 for k in COUNTS):
        raise ValueError("invalid token counts")
    if row["prompt_tokens"] + row["completion_tokens"] != row["total_tokens"]:
        raise ValueError("token arithmetic mismatch")
    if row["reasoning_tokens"] is not None and (
        type(row["reasoning_tokens"]) is not int or
        not 0 <= row["reasoning_tokens"] <= row["completion_tokens"]
    ):
        raise ValueError("invalid reasoning token count")
    if row["queue_state"] not in ("candidate", "rejected", "resource_hold"):
        raise ValueError("invalid queue state")
    if row["finish_reason"] not in ("stop", "length"):
        raise ValueError("invalid finish reason")
    if row["queue_state"] == "candidate" and row["finish_reason"] != "stop":
        raise ValueError("incomplete candidate response")
    if row["source_revision"] is not None and (
        not isinstance(row["source_revision"], str) or not re.fullmatch(r"[0-9a-f]{40}", row["source_revision"])
    ):
        raise ValueError("invalid source revision")
    if row["duration_seconds"] is not None and (
        type(row["duration_seconds"]) not in (int, float) or not 0 <= row["duration_seconds"] <= 86400
    ):
        raise ValueError("invalid duration")
    if row["peak_temperature_mC"] is not None and (
        type(row["peak_temperature_mC"]) is not int or not -50000 <= row["peak_temperature_mC"] <= 150000
    ):
        raise ValueError("invalid recorded temperature")
    provider_key = _sha(_canonical([row["host"], row["model"], row["provider_response_id"]]))
    return {**{k: v for k, v in row.items() if v is not None},
            "provider_receipt_key": provider_key, "payload_sha256": _sha(_canonical(row))}


def load_export(directory: Path):
    """Verify the exact handoff manifest and row accounting before any write."""
    directory = Path(directory)
    with (directory / "manifest.json").open("rb") as f:
        manifest_raw = f.read(MAX_EXPORT_BYTES + 1)
    with (directory / "observations.jsonl").open("rb") as f:
        raw = f.read(MAX_EXPORT_BYTES + 1)
    if len(manifest_raw) > MAX_EXPORT_BYTES or len(raw) > MAX_EXPORT_BYTES:
        raise ValueError("export exceeds size limit")
    manifest = json.loads(manifest_raw, object_pairs_hook=_unique)
    if not isinstance(manifest, dict) or manifest.get("schema") != EXPORT or manifest.get("sha256") != _sha(raw):
        raise ValueError("export integrity mismatch")
    if (type(manifest.get("production_claims")) is not int or manifest["production_claims"] != 0 or
            manifest.get("graph_import_performed") is not False or
            manifest.get("content_exported") is not False):
        raise ValueError("invalid export scope")
    rows = [validate_row(json.loads(line, object_pairs_hook=_unique)) for line in raw.splitlines()]
    if not rows or type(manifest.get("records")) is not int or len(rows) != manifest["records"]:
        raise ValueError("export record count mismatch")
    for key in ("observation_id", "provider_receipt_key", "job_id", "provider_response_id"):
        if len({r[key] for r in rows}) != len(rows):
            raise ValueError("duplicate observation or provider receipt")
    totals = {}
    for row in rows:
        key = row["host"] + " / " + row["model"]
        total = totals.setdefault(key, dict.fromkeys(("responses", *COUNTS), 0))
        total["responses"] += 1
        for count in COUNTS:
            total[count] += row[count]
    mt, ms = manifest.get("totals"), manifest.get("states")
    if (not isinstance(mt, dict) or not isinstance(ms, dict) or
        any(not isinstance(v, dict) or any(type(n) is not int or n < 0 for n in v.values()) for v in mt.values()) or
        any(type(n) is not int or n < 0 for n in ms.values())):
        raise ValueError("invalid manifest tally types")
    if totals != mt or dict(Counter(r["queue_state"] for r in rows)) != ms:
        raise ValueError("manifest accounting mismatch")
    return rows


def import_observations(session, directory: Path):
    """Atomic replay-safe import. Requires explicitly installed uniqueness constraints.

    Does not create Task, AgentRun, TraceEvent or runtime admission records.
    No execution timestamp is invented; imported_at_ms records ingestion only.
    """
    rows = load_export(directory)

    def write(tx):
        constraints = {tuple(r["properties"]) for r in tx.run(
            "SHOW CONSTRAINTS YIELD type,labelsOrTypes,properties "
            "WHERE type IN ['UNIQUENESS','NODE_PROPERTY_UNIQUENESS'] "
            "AND labelsOrTypes=['LocalReviewObservation'] RETURN properties"
        )}
        if not {("observation_id",), ("provider_receipt_key",)} <= constraints:
            raise ValueError("local observation uniqueness constraints missing")
        result = list(tx.run(
            "UNWIND $rows AS row "
            "MERGE (o:LocalReviewObservation {provider_receipt_key:row.provider_receipt_key}) "
            "ON CREATE SET o += row, o.imported_at_ms=timestamp() "
            "RETURN o.observation_id AS id, properties(o) AS props",
            rows=rows))
        expected = {r["observation_id"]: _canonical(r) for r in rows}
        actual = {r["id"]: _canonical({k: v for k, v in r["props"].items() if k != "imported_at_ms"}) for r in result}
        if (len(result) != len(rows) or actual != expected or
            any(type(r["props"].get("imported_at_ms")) is not int or r["props"]["imported_at_ms"] < 0 for r in result)):
            raise ValueError("conflicting immutable observation")
        return {"observations": len(rows), "total_tokens": sum(r["total_tokens"] for r in rows),
                "production_admission": False}

    return session.execute_write(write)


def summarize_observations(session):
    """Historical, operator-only evidence; never infer live capacity or readiness."""
    records = list(session.run(
        "MATCH (o:LocalReviewObservation) "
        "WHERE o.schema=$schema AND o.source='persistent-local-review' "
        "AND o.production_claim=false AND o.production_admission=false "
        "AND o.engineering_acceptance_verified=false "
        "RETURN o.host AS host,o.model AS model,o.queue_state AS queue_state,"
        "count(o) AS responses,sum(o.prompt_tokens) AS prompt_tokens,"
        "sum(o.completion_tokens) AS completion_tokens,sum(o.total_tokens) AS total_tokens "
        "ORDER BY host,model,queue_state", schema=SCHEMA))
    groups = [dict(record) for record in records]
    totals = {key: sum(row[key] for row in groups) for key in ("responses", *COUNTS)}
    return {"schema": "assistx.local-review-summary.v1", "historical_only": True,
            "production_admission": False, "engineering_acceptance_verified": False,
            "status": "recorded" if groups else "no_imported_evidence",
            "groups": groups, "totals": totals}
