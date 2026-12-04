#!/usr/bin/env python3
"""Bounded synthetic cold-tier replication and restore benchmark.

The benchmark is capped at one million synthetic keys. The source index,
compaction, and restore staging live under local scratch. An optional
--replica-dir points at an already-mounted NAS directory and leaves the
replica attempt there for inspection. No production database is opened.
"""

import argparse
import hashlib
import hmac
import json
import os
import resource
import secrets
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPOSITORY_ROOT / "src"))

from assistx.heavy_cold_tombstone import compact_partitioned_index_to_cold
from assistx.heavy_cold_tombstone_replica import (
    replicate_cold_snapshot,
    restore_cold_replica,
    verify_cold_replica,
)
from assistx.heavy_partitioned_tombstone import PartitionedExactTombstoneIndex


def _key(root_key, domain, number):
    return hmac.new(
        root_key,
        domain + number.to_bytes(8, "big"),
        hashlib.sha256,
    ).digest()


def _tree_bytes(root):
    return sum(path.stat().st_size for path in root.rglob("*") if path.is_file())


def _available_bytes(path):
    stats = os.statvfs(path)
    return stats.f_bavail * stats.f_frsize


def _mount_root(path):
    for candidate in (path, *path.parents):
        if os.path.ismount(candidate):
            return candidate
    return None


def _mount_type(path):
    resolved = path.resolve()
    matches = []
    try:
        with Path("/proc/self/mountinfo").open(encoding="utf-8") as stream:
            for line in stream:
                left, separator, right = line.partition(" - ")
                if not separator:
                    continue
                fields = left.split()
                if len(fields) < 5:
                    continue
                mount_text = fields[4]
                for escaped, literal in (
                    ("\\040", " "),
                    ("\\011", "\\t"),
                    ("\\012", "\\n"),
                    ("\\134", "\\\\"),
                ):
                    mount_text = mount_text.replace(escaped, literal)
                mount_point = Path(mount_text)
                if resolved == mount_point or mount_point in resolved.parents:
                    filesystem = right.split()[0]
                    matches.append((len(str(mount_point)), filesystem))
    except OSError:
        return None
    return max(matches)[1] if matches else None


def _peak_rss_bytes():
    value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(value if sys.platform == "darwin" else value * 1024)


def _run(
    local_root,
    replica_root,
    *,
    rows,
    lookups,
    batch_size,
    replica_target_is_nas,
    replica_mount_type,
):
    root_key = secrets.token_bytes(32)
    binding = hashlib.sha256(
        b"cold-replica-benchmark-binding.v1\0" + root_key
    ).hexdigest()
    database = local_root / "synthetic-index.sqlite"
    cold_root = local_root / "cold"
    restore_root = local_root / "restored"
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
            (
                _key(root_key, b"synthetic-event.v1\0", number)
                for number in range(rows)
            ),
            batch_size=batch_size,
        )
        connection.commit()
        insert_seconds = time.perf_counter() - started
        if inserted != rows:
            raise RuntimeError("synthetic source index count mismatch")

        started = time.perf_counter()
        connection.execute("BEGIN")
        cold = compact_partitioned_index_to_cold(
            cold_root,
            index,
            connection,
            key_epoch=hashlib.sha256(b"cold-replica-key-epoch.v1\0" + root_key).hexdigest(),
        )
        connection.commit()
        compaction_seconds = time.perf_counter() - started
        source_audit = cold.audit()
        if source_audit["rows"] != rows:
            raise RuntimeError("cold snapshot count mismatch")

        started = time.perf_counter()
        replica = replicate_cold_snapshot(
            cold_root,
            replica_root,
            namespace="synthetic_retired_event",
            binding=binding,
            key_epoch=hashlib.sha256(
                b"cold-replica-key-epoch.v1\0" + root_key
            ).hexdigest(),
        )
        replication_seconds = time.perf_counter() - started

        started = time.perf_counter()
        verified = verify_cold_replica(
            replica_root,
            replica.replica_id,
            expected_receipt_sha256=replica.receipt_sha256,
        )
        verification_seconds = time.perf_counter() - started
        if verified.manifest_sha256 != cold.manifest_digest_sha256:
            raise RuntimeError("replica manifest differs from source snapshot")

        started = time.perf_counter()
        restored = restore_cold_replica(
            replica_root,
            replica.replica_id,
            restore_root,
            # This is a synthetic benchmark expectation from the source under
            # test, not a production external-witness assertion.
            expected_manifest_sha256=cold.manifest_digest_sha256,
            expected_receipt_sha256=replica.receipt_sha256,
        )
        restore_seconds = time.perf_counter() - started
        restored_audit = restored.audit()
        if (
            restored.manifest_digest_sha256 != cold.manifest_digest_sha256
            or restored_audit["rows"] != source_audit["rows"]
            or restored_audit["content_root_sha256"]
            != source_audit["content_root_sha256"]
        ):
            raise RuntimeError("restored cold snapshot differs from source")

        sample = min(rows, lookups)
        started = time.perf_counter()
        for number in range(sample):
            if not restored.contains(
                _key(root_key, b"synthetic-event.v1\0", number)
            ):
                raise RuntimeError("restored exact hit lookup failed")
        hit_seconds = time.perf_counter() - started

        started = time.perf_counter()
        for number in range(sample):
            if restored.contains(
                _key(root_key, b"synthetic-miss.v1\0", number)
            ):
                raise RuntimeError("restored exact miss lookup returned a false positive")
        miss_seconds = time.perf_counter() - started

        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise RuntimeError("synthetic source SQLite integrity check failed")
        checkpoint = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if checkpoint[0] != 0:
            raise RuntimeError("synthetic source WAL checkpoint remained busy")
        connection.close()

        replica_attempt = replica_root / "replicas" / replica.replica_id
        return {
            "schema": "assistx.cold-tombstone-replica-benchmark.v1",
            "run_id": secrets.token_hex(12),
            "synthetic_only": True,
            "rows": rows,
            "inserted": inserted,
            "batch_size": batch_size,
            "partitions": source_audit["partition_count"],
            "active_partitions": source_audit["active_partitions"],
            "key_payload_bytes": source_audit["key_payload_bytes"],
            "insert_seconds": round(insert_seconds, 6),
            "compaction_seconds": round(compaction_seconds, 6),
            "replication_seconds": round(replication_seconds, 6),
            "readback_verification_seconds": round(verification_seconds, 6),
            "restore_seconds": round(restore_seconds, 6),
            "hit_lookups": sample,
            "hit_lookup_seconds": round(hit_seconds, 6),
            "miss_lookups": sample,
            "miss_lookup_seconds": round(miss_seconds, 6),
            "source_sqlite_bytes": database.stat().st_size,
            "local_cold_bytes": _tree_bytes(cold_root),
            "replica_bytes": _tree_bytes(replica_attempt),
            "restored_bytes": _tree_bytes(restore_root),
            "replica_id": replica.replica_id,
            "replica_receipt_sha256": replica.receipt_sha256,
            "manifest_sha256": cold.manifest_digest_sha256,
            "content_root_sha256": source_audit["content_root_sha256"],
            "replica_readback_verified": True,
            "restore_verified": True,
            "same_host_replica_readback": True,
            "replica_target_is_nas": replica_target_is_nas,
            "replica_mount_type": replica_mount_type,
            "replica_retained": replica_target_is_nas,
            "external_witness_anchored": False,
            "production_retention_authorized": False,
            "production_deletion_performed": False,
            "sqlite_integrity": integrity,
            "wal_checkpoint": list(checkpoint),
            "peak_rss_bytes": _peak_rss_bytes(),
            "replica_path": str(replica_attempt) if replica_target_is_nas else None,
        }
    finally:
        connection.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=1_000_000)
    parser.add_argument("--lookups", type=int, default=100_000)
    parser.add_argument("--batch-size", type=int, default=4096)
    parser.add_argument("--tmp-dir", type=Path, default=Path.home() / ".cache")
    parser.add_argument(
        "--replica-dir",
        type=Path,
        help="existing mounted NAS directory; omitted means a disposable local replica",
    )
    args = parser.parse_args()
    if not 1 <= args.rows <= 1_000_000:
        parser.error("--rows must be between 1 and 1,000,000")
    if not 1 <= args.lookups <= 1_000_000:
        parser.error("--lookups must be between 1 and 1,000,000")
    if not 1 <= args.batch_size <= 65_536:
        parser.error("--batch-size must be between 1 and 65,536")
    if not args.tmp_dir.is_absolute() or not args.tmp_dir.is_dir():
        parser.error("--tmp-dir must be an existing absolute local directory")
    if args.replica_dir is not None and (
        not args.replica_dir.is_absolute() or not args.replica_dir.is_dir()
    ):
        parser.error("--replica-dir must be an existing absolute mounted directory")
    replica_mount_type = None
    if args.replica_dir is not None:
        replica_mount = _mount_root(args.replica_dir)
        scratch_mount = _mount_root(args.tmp_dir)
        if replica_mount is None or replica_mount == scratch_mount:
            parser.error("--replica-dir must reside on a mount separate from local scratch")
        replica_mount_type = _mount_type(args.replica_dir)
        if replica_mount_type not in {"cifs", "smb3"}:
            parser.error("--replica-dir must reside on a CIFS/SMB NAS mount")

    local_required = max(512 * 1024**2, args.rows * 128)
    if _available_bytes(args.tmp_dir) < local_required:
        parser.error("insufficient local scratch headroom for the bounded benchmark")
    if args.replica_dir is not None:
        replica_required = max(256 * 1024**2, args.rows * 64)
        if _available_bytes(args.replica_dir) < replica_required:
            parser.error("insufficient replica target headroom")

    with tempfile.TemporaryDirectory(
        prefix="assistx-cold-replica-", dir=args.tmp_dir
    ) as temporary:
        local_root = Path(temporary)
        if args.replica_dir is None:
            replica_root = local_root / "replica-root"
            replica_root.mkdir()
        else:
            replica_root = args.replica_dir
        report = _run(
            local_root,
            replica_root,
            rows=args.rows,
            lookups=args.lookups,
            batch_size=args.batch_size,
            replica_target_is_nas=args.replica_dir is not None,
            replica_mount_type=replica_mount_type,
        )
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()
