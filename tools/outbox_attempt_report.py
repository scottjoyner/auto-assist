#!/usr/bin/env python3
"""Read-only outbox attempt-bucket report.

Additive helper: loads the already-landed
``src/assistx/outbox_attempt_buckets.py`` contract and reports bucket counts
for a caller-supplied SQLite database opened strictly ``mode=ro``.

Prints one bounded JSON object to stdout. Never writes, never emits row
contents or credentials. Exit 1 on unreadable/malformed databases.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, Optional

ROOT = Path(__file__).resolve().parents[1]
_MODULE_PATH = ROOT / "src" / "assistx" / "outbox_attempt_buckets.py"


def _load_contract():
    spec = importlib.util.spec_from_file_location(
        "assistx_outbox_attempt_buckets", _MODULE_PATH
    )
    if spec is None or spec.loader is None:
        raise ImportError("cannot load outbox attempt-bucket contract")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def build_report(db_path: str) -> Dict[str, Any]:
    """Aggregate (status, attempt_count) rows into the contract's buckets."""
    contract = _load_contract()
    classify = contract.classify_outbox_attempt_count
    buckets = tuple(contract.ATTEMPT_BUCKETS)
    path = os.path.expanduser(str(db_path))
    if not path or not os.path.isfile(path):
        raise ValueError("database not readable")
    uri = f"file:{path}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    try:
        rows = conn.execute("SELECT status, attempt_count FROM outbox").fetchall()
    finally:
        conn.close()
    counts = {name: 0 for name in buckets}
    for status, attempt_count in rows:
        bucket = classify(status, attempt_count)
        counts[bucket] = counts.get(bucket, 0) + 1
    total = len(rows)
    # Report-only invariant: flag rows outside a known bucket or a bucket sum
    # that disagrees with total. This tool never enforces or writes anything.
    invariant = {
        "buckets_sum_equals_total": sum(counts.values()) == total,
        "unknown_buckets": sorted(b for b in counts if b not in buckets),
        "fail_closed": set(counts) <= set(buckets),
    }
    return {
        "db_path": path,
        "total": total,
        "attempt_buckets": counts,
        "invariant": invariant,
    }


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Report outbox attempt buckets from a SQLite DB (read-only)."
    )
    parser.add_argument("db_path", help="path to the SQLite outbox database")
    args = parser.parse_args(argv)
    try:
        report = build_report(args.db_path)
    except (ValueError, OSError, sqlite3.Error, ImportError):
        # Keep stderr bounded and secret-free: never echo exception text,
        # which may embed the caller-supplied path or SQL.
        print("error: database is unreadable or malformed", file=sys.stderr)
        return 1
    print(json.dumps(report, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
