#!/usr/bin/env python3
"""Synthetic local-disk microbenchmark for partitioned exact tombstone indexes."""

import argparse
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import tempfile
import time
from pathlib import Path

from assistx.heavy_partitioned_tombstone import PartitionedExactTombstoneIndex


def _key(root_key, domain, number):
    return hmac.new(
        root_key,
        domain + number.to_bytes(8, "big"),
        hashlib.sha256,
    ).digest()


def _run(database, *, rows, lookups, batch_size):
    root_key = secrets.token_bytes(32)
    binding = hashlib.sha256(b"partitioned-tombstone-binding.v1\0" + root_key).hexdigest()
    connection = sqlite3.connect(
        database,
        timeout=30,
        isolation_level=None,
        cached_statements=512,
    )
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("PRAGMA temp_store=MEMORY")
        connection.execute("PRAGMA cache_size=-65536")
        connection.execute("BEGIN IMMEDIATE")
        index = PartitionedExactTombstoneIndex("synthetic_retired_event")
        index.bind(connection, binding=binding)
        connection.commit()

        started = time.perf_counter()
        connection.execute("BEGIN IMMEDIATE")
        inserted = index.insert_many(
            connection,
            (_key(root_key, b"synthetic-event.v1\0", number) for number in range(rows)),
            batch_size=batch_size,
        )
        connection.commit()
        insert_seconds = time.perf_counter() - started
        if inserted != rows:
            raise RuntimeError("partitioned tombstone insert count mismatch")

        sample = min(rows, lookups)
        started = time.perf_counter()
        for number in range(sample):
            key = _key(root_key, b"synthetic-event.v1\0", number)
            if not index.contains(connection, key):
                raise RuntimeError("exact tombstone hit lookup failed")
        hit_seconds = time.perf_counter() - started

        started = time.perf_counter()
        for number in range(sample):
            key = _key(root_key, b"synthetic-miss.v1\0", number)
            if index.contains(connection, key):
                raise RuntimeError("exact tombstone miss lookup false positive")
        miss_seconds = time.perf_counter() - started

        started = time.perf_counter()
        audit = index.audit(connection, expected_count=rows)
        audit_seconds = time.perf_counter() - started

        started = time.perf_counter()
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        integrity_seconds = time.perf_counter() - started
        if integrity != "ok":
            raise RuntimeError("SQLite integrity check failed")

        checkpoint = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if checkpoint[0] != 0:
            raise RuntimeError("SQLite WAL checkpoint remained busy")
        page_size = connection.execute("PRAGMA page_size").fetchone()[0]
        page_count = connection.execute("PRAGMA page_count").fetchone()[0]
        freelist = connection.execute("PRAGMA freelist_count").fetchone()[0]
        connection.close()
        database_bytes = Path(database).stat().st_size

        return {
            "schema": "assistx.partitioned-exact-tombstone-benchmark.v1",
            "run_id": secrets.token_hex(12),
            "synthetic_only": True,
            "production_retention_authorized": False,
            "production_deletion_performed": False,
            "rows": rows,
            "partitions": audit["partition_count"],
            "active_partitions": audit["active_partitions"],
            "key_bytes": 32,
            "key_payload_bytes": audit["key_payload_bytes"],
            "inserted": inserted,
            "insert_seconds": round(insert_seconds, 6),
            "insert_rows_per_second": round(rows / insert_seconds, 2),
            "hit_lookups": sample,
            "hit_lookup_seconds": round(hit_seconds, 6),
            "hit_lookups_per_second": round(sample / hit_seconds, 2) if hit_seconds else None,
            "miss_lookups": sample,
            "miss_lookup_seconds": round(miss_seconds, 6),
            "miss_lookups_per_second": round(sample / miss_seconds, 2) if miss_seconds else None,
            "audit_seconds": round(audit_seconds, 6),
            "content_root_sha256": audit["content_root_sha256"],
            "root_authentic": audit["root_authentic"],
            "external_monotonic_anchor": audit["external_monotonic_anchor"],
            "integrity_check_seconds": round(integrity_seconds, 6),
            "sqlite_integrity": integrity,
            "sqlite_page_size": page_size,
            "sqlite_page_count": page_count,
            "sqlite_freelist_pages": freelist,
            "database_bytes": database_bytes,
            "wal_checkpoint": list(checkpoint),
            "exact": audit["exact"],
            "false_positive_possible": audit["false_positive_possible"],
            "partition_rows": audit["partition_rows"],
        }
    finally:
        if connection:
            connection.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=100_000)
    parser.add_argument("--lookups", type=int, default=100_000)
    parser.add_argument("--batch-size", type=int, default=4096)
    parser.add_argument("--tmp-dir", type=Path, default=Path("/home/scott/.cache"))
    args = parser.parse_args()
    if not 1 <= args.rows <= 10_000_000:
        parser.error("--rows must be between 1 and 10,000,000")
    if not 1 <= args.lookups <= 1_000_000:
        parser.error("--lookups must be between 1 and 1,000,000")
    if not 1 <= args.batch_size <= 65_536:
        parser.error("--batch-size must be between 1 and 65,536")
    if not args.tmp_dir.is_absolute() or not args.tmp_dir.is_dir():
        parser.error("--tmp-dir must be an existing absolute directory")
    available = os.statvfs(args.tmp_dir).f_bavail * os.statvfs(args.tmp_dir).f_frsize
    if available < max(256 * 1024**2, args.rows * 128):
        parser.error("insufficient local disk headroom for synthetic index benchmark")

    with tempfile.TemporaryDirectory(prefix="assistx-tombstone-index-", dir=args.tmp_dir) as temp:
        database = Path(temp) / "index.sqlite"
        report = _run(
            database,
            rows=args.rows,
            lookups=args.lookups,
            batch_size=args.batch_size,
        )
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()
