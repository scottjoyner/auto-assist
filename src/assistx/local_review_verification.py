"""Validate retained local-review exports without granting execution authority."""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter, defaultdict

SCHEMA = "assistx.local-review-observation.v1"
FIELDS = frozenset("""schema source host job_id response_sha256 provider_response_id model
source_file source_revision source_sha256 finish_reason prompt_tokens completion_tokens
total_tokens reasoning_tokens queue_state duration_seconds peak_temperature_mC
production_claim production_admission engineering_acceptance_verified observation_id""".split())
FALSE_FLAGS = ("production_claim", "production_admission", "engineering_acceptance_verified")
MANIFEST_FLAGS = ("graph_import_performed", "content_exported")
STATES = {"candidate", "rejected", "resource_hold"}
HEX64 = re.compile(r"[0-9a-f]{64}")
HEX40 = re.compile(r"[0-9a-f]{40}")
MAX_EXPORT = 32 * 1024 * 1024


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _decode(raw):
    return json.loads(raw, object_pairs_hook=_unique_object,
                      parse_constant=lambda _: (_ for _ in ()).throw(ValueError("nonfinite JSON")))


def _require(ok, reason):
    if not ok:
        raise ValueError(reason)


def _integer(value):
    return type(value) is int and value >= 0


def _text(value):
    return isinstance(value, str) and 0 < len(value) <= 512 and not any(ord(c) < 32 for c in value)


def _hex(value, pattern):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def verify_export(raw: bytes, manifest: dict) -> dict:
    """Return an observation-only tally; never access a graph or model endpoint."""
    _require(isinstance(raw, bytes) and 0 < len(raw) <= MAX_EXPORT, "invalid export size")
    _require(isinstance(manifest, dict) and manifest.get("schema") == "assistx.local-review-export.v1",
             "invalid manifest schema")
    _require(all(manifest.get(k) is False for k in MANIFEST_FLAGS)
             and type(manifest.get("production_claims")) is int
             and manifest["production_claims"] == 0, "manifest authority flags invalid")
    digest = hashlib.sha256(raw).hexdigest()
    _require(manifest.get("sha256") == digest, "export digest mismatch")
    rows = raw.splitlines()
    _require(type(manifest.get("records")) is int and manifest["records"] == len(rows),
             "record count mismatch")
    seen = set()
    jobs = set()
    provider_ids = set()
    totals = defaultdict(Counter)
    states = Counter()
    for line in rows:
        row = _decode(line)
        _require(isinstance(row, dict) and set(row) == FIELDS, "unexpected observation fields")
        _require(row["schema"] == SCHEMA and row["source"] == "persistent-local-review",
                 "invalid observation schema")
        _require(all(row[k] is False for k in FALSE_FLAGS), "observation authority flags invalid")
        _require(all(_text(row[k]) for k in ("host", "model", "provider_response_id", "source_file")),
                 "invalid observation identity")
        _require(all(_hex(row[k], HEX64) for k in ("job_id", "response_sha256", "source_sha256", "observation_id")),
                 "invalid observation digest")
        _require(row["source_revision"] is None or _hex(row["source_revision"], HEX40),
                 "invalid source revision")
        expected = hashlib.sha256(("local-review-v1\0" + row["host"] + "\0" +
                                   row["job_id"] + "\0" + row["response_sha256"]).encode()).hexdigest()
        _require(row["observation_id"] == expected, "observation identity mismatch")
        _require(row["observation_id"] not in seen and row["job_id"] not in jobs
                 and row["provider_response_id"] not in provider_ids, "duplicate receipt identity")
        seen.add(row["observation_id"])
        jobs.add(row["job_id"])
        provider_ids.add(row["provider_response_id"])
        _require(all(_integer(row[k]) for k in ("prompt_tokens", "completion_tokens", "total_tokens")),
                 "invalid token count")
        _require(row["prompt_tokens"] + row["completion_tokens"] == row["total_tokens"], "token mismatch")
        reasoning = row["reasoning_tokens"]
        _require(reasoning is None or (_integer(reasoning) and reasoning <= row["completion_tokens"]),
                 "invalid reasoning count")
        duration = row["duration_seconds"]
        _require(duration is None or (type(duration) in (int, float) and
                 0 <= duration <= 86400), "invalid duration")
        temp = row["peak_temperature_mC"]
        _require(temp is None or _integer(temp), "invalid temperature")
        _require(isinstance(row["queue_state"], str) and isinstance(row["finish_reason"], str)
                 and row["queue_state"] in STATES and row["finish_reason"] in {"stop", "length"},
                 "invalid response state")
        _require(row["queue_state"] != "candidate" or row["finish_reason"] == "stop",
                 "incomplete candidate response")
        key = row["host"] + " / " + row["model"]
        totals[key].update({"responses": 1, **{k: row[k] for k in
                           ("prompt_tokens", "completion_tokens", "total_tokens")}})
        states[row["queue_state"]] += 1
    expected_totals = {k: dict(v) for k, v in totals.items()}
    mt, ms = manifest.get("totals"), manifest.get("states")
    _require(isinstance(mt, dict) and isinstance(ms, dict) and
             all(isinstance(v, dict) and all(_integer(n) for n in v.values()) for v in mt.values()) and
             all(_integer(n) for n in ms.values()), "invalid manifest tally types")
    _require(mt == expected_totals and ms == dict(states), "manifest tally mismatch")
    return {"schema": "assistx.local-review-verification.v1", "sha256": digest,
            "records": len(rows), "totals": expected_totals, "states": dict(states),
            "export_integrity_verified": True, "original_responses_verified": False,
            "engineering_acceptance_verified": False, "production_claims": 0,
            "production_admission": False, "graph_import_performed": False}


def main():
    import argparse
    from pathlib import Path
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("observations", type=Path)
    parser.add_argument("manifest", type=Path)
    args = parser.parse_args()
    with args.observations.open("rb") as f:
        raw = f.read(MAX_EXPORT + 1)
    with args.manifest.open("rb") as f:
        manifest_raw = f.read(MAX_EXPORT + 1)
    try:
        _require(len(manifest_raw) <= MAX_EXPORT, "manifest exceeds size limit")
        manifest = _decode(manifest_raw)
        result = verify_export(raw, manifest)
    except ValueError as exc:
        parser.exit(2, "verification failed: " + str(exc) + "\n")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
