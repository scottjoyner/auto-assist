#!/usr/bin/env python3
"""Paired process-level benchmark for pinned Python and Rust allocation implementations."""
from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import time
from pathlib import Path

PYTHON_DRIVER = r"""
import json, sys, types
from pathlib import Path
root = Path(sys.argv[1])
sys.path.insert(0, str(root / "src"))
package = types.ModuleType("assistx")
package.__path__ = [str(root / "src/assistx")]
sys.modules["assistx"] = package
from assistx.allocation_engine import build_allocation_plan
for line in sys.stdin:
    value = json.loads(line)
    result = build_allocation_plan(
        value["tasks"], value["nodes"], value["value_matrix"],
        value.get("skill_profiles", ()), value.get("cache_manifests", ()),
        value.get("context_packets", ()),
    )
    print(json.dumps(result, separators=(",", ":"), ensure_ascii=False, allow_nan=False))
"""


def execute(command: list[str], payload: bytes) -> bytes:
    result = subprocess.run(command, input=payload, capture_output=True, timeout=60, check=True)
    return result.stdout


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, required=True)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--fixtures", type=Path, required=True)
    parser.add_argument("--trials", type=int, default=8)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if not 3 <= args.trials <= 30:
        raise SystemExit("--trials must be between 3 and 30")

    rows = [json.loads(line) for line in args.fixtures.read_text(encoding="utf-8").splitlines()]
    payload = "".join(
        json.dumps(row["input"], separators=(",", ":"), ensure_ascii=False, allow_nan=False) + "\n"
        for row in rows
    ).encode()
    python_command = [sys.executable, "-c", PYTHON_DRIVER, str(args.repo_root.resolve())]
    rust_command = [str(args.binary.resolve())]

    def paired_run(command: list[str]) -> tuple[float, bytes]:
        start = time.perf_counter()
        output = execute(command, payload)
        return (time.perf_counter() - start) * 1000.0, output

    py_warm = paired_run(python_command)[1]
    rs_warm = paired_run(rust_command)[1]
    expected = [row["expected"] for row in rows]
    if [json.loads(line) for line in py_warm.splitlines()] != expected:
        raise SystemExit("Python runner no longer reproduces the pinned oracle")
    if [json.loads(line) for line in rs_warm.splitlines()] != expected:
        raise SystemExit("Rust runner does not match the pinned oracle")

    python_ms: list[float] = []
    rust_ms: list[float] = []
    for _ in range(args.trials):
        elapsed, py_output = paired_run(python_command)
        python_ms.append(elapsed)
        elapsed, rs_output = paired_run(rust_command)
        rust_ms.append(elapsed)
        if [json.loads(line) for line in py_output.splitlines()] != [
            json.loads(line) for line in rs_output.splitlines()
        ]:
            raise SystemExit("paired benchmark observed a behavioral mismatch")

    python_median = statistics.median(python_ms)
    rust_median = statistics.median(rust_ms)
    report = {
        "case_count": len(rows),
        "input_bytes": len(payload),
        "warmups_per_implementation": 1,
        "paired_trials": args.trials,
        "python_ms": python_ms,
        "rust_ms": rust_ms,
        "median_python_ms": python_median,
        "median_rust_ms": rust_median,
        "process_speedup": python_median / rust_median if rust_median else None,
        "scope": (
            "fresh process startup + JSONL parsing + allocation forecast + JSONL serialization; "
            "synthetic replay; no service I/O"
        ),
    }
    rendered = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.write_text(rendered, encoding="utf-8")
    print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
