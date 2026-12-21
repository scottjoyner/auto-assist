#!/usr/bin/env python3
"""Differentially replay pinned AssistX allocation fixtures against a Rust binary."""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from pathlib import Path

EXPECTED_FIXTURE_SHA256 = "b2d24be1869783bce5df81fb34eed2e11ffcf8ef1df38449e8a309ce3771ddff"
EXPECTED_CASES = 265
MAX_LINE = 8 * 1024 * 1024


def run(binary: Path, payload: bytes, timeout: int = 30) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [str(binary.resolve())],
        input=payload,
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def rejected(binary: Path, name: str, payload: bytes) -> dict:
    result = run(binary, payload, timeout=10)
    return {
        "name": name,
        "rejected": result.returncode == 2 and not result.stdout,
        "return_code": result.returncode,
        "stdout_bytes": len(result.stdout),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("fixtures", type=Path)
    args = parser.parse_args()
    raw = args.fixtures.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != EXPECTED_FIXTURE_SHA256:
        raise SystemExit(f"fixture SHA-256 mismatch: {digest}")
    rows = [json.loads(line) for line in raw.splitlines()]
    if len(rows) != EXPECTED_CASES or len({row["id"] for row in rows}) != EXPECTED_CASES:
        raise SystemExit("unexpected fixture count or duplicate case IDs")

    payload = "".join(
        json.dumps(row["input"], separators=(",", ":"), ensure_ascii=False, allow_nan=False) + "\n"
        for row in rows
    ).encode()
    first = run(args.binary, payload)
    if first.returncode != 0:
        raise SystemExit(f"candidate failed ({first.returncode}): {first.stderr.decode(errors='replace')}")
    actual = [json.loads(line) for line in first.stdout.splitlines()]
    if len(actual) != len(rows):
        raise SystemExit(f"candidate returned {len(actual)} lines for {len(rows)} cases")

    mismatches = []
    advisory_violations = []
    for row, answer in zip(rows, actual, strict=True):
        if answer != row["expected"]:
            mismatches.append(row["id"])
        if any(item.get("executable") is not False for item in answer.get("recommendations", [])):
            advisory_violations.append(row["id"])

    repeated = run(args.binary, payload)
    deterministic = repeated.returncode == 0 and repeated.stdout == first.stdout
    controls = [
        rejected(args.binary, "invalid_json", b"not JSON\n"),
        rejected(args.binary, "non_object_task", b'{"tasks":[null],"nodes":[],"value_matrix":{}}\n'),
        rejected(args.binary, "oversize_line", b"x" * (MAX_LINE + 1) + b"\n"),
        rejected(args.binary, "too_many_tasks", (
            json.dumps({"tasks": [{}] * 10001, "nodes": [], "value_matrix": {}}).encode() + b"\n"
        )),
        rejected(args.binary, "missing_nodes", b'{"tasks":[],"value_matrix":{}}\n'),
        rejected(args.binary, "non_string_node_identity", json.dumps({
            "tasks": [], "nodes": [{"hostname": 42}], "value_matrix": {"entries": []}
        }).encode() + b"\n"),
        rejected(args.binary, "boolean_node_identity", json.dumps({
            "tasks": [], "nodes": [{"hostname": True}], "value_matrix": {"entries": []}
        }).encode() + b"\n"),
        rejected(args.binary, "list_node_identity", json.dumps({
            "tasks": [], "nodes": [{"hostname": ["xwing"]}], "value_matrix": {"entries": []}
        }).encode() + b"\n"),
        rejected(args.binary, "list_model_identifier", json.dumps({
            "tasks": [], "nodes": [{"hostname": "n", "loaded_models": [["m"]]}],
            "value_matrix": {"entries": []}
        }).encode() + b"\n"),
        rejected(args.binary, "non_string_required_capability", json.dumps({
            "tasks": [{"id": "t", "status": "READY", "required_capabilities": [42]}],
            "nodes": [], "value_matrix": {"entries": []}
        }).encode() + b"\n"),
        rejected(args.binary, "non_string_node_capability", json.dumps({
            "tasks": [], "nodes": [{"hostname": "n", "capabilities": [42]}],
            "value_matrix": {"entries": []}
        }).encode() + b"\n"),
        rejected(args.binary, "non_array_loaded_models", json.dumps({
            "tasks": [], "nodes": [{"hostname": "n", "loaded_models": "model"}],
            "value_matrix": {"entries": []}
        }).encode() + b"\n"),
        rejected(args.binary, "non_string_metric_identity", json.dumps({
            "tasks": [], "nodes": [],
            "value_matrix": {"entries": [{"node_id": "n", "model_id": 42}]}
        }).encode() + b"\n"),
        rejected(args.binary, "non_string_cache_affinity", json.dumps({
            "tasks": [{"id": "t", "status": "READY",
                       "payload": {"kv_cache": {"affinity_node_id": 42}}}],
            "nodes": [], "value_matrix": {"entries": []}
        }).encode() + b"\n"),
    ]

    report = {
        "fixture_sha256": digest,
        "binary_sha256": hashlib.sha256(args.binary.read_bytes()).hexdigest(),
        "cases": len(rows),
        "parity": len(rows) - len(mismatches),
        "mismatches": mismatches,
        "deterministic": deterministic,
        "advisory_violations": advisory_violations,
        "negative_controls": controls,
    }
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if not mismatches and deterministic and not advisory_violations and all(
        item["rejected"] for item in controls
    ) else 1


if __name__ == "__main__":
    raise SystemExit(main())
