#!/usr/bin/env python3
"""Bounded synthetic benchmark for v3 inbox archive projection and cold handoff.

Builds a real authenticated graph archive from synthetic transition batches,
derives both inbox replay-index domains, compacts each exact index, replicates
the cold snapshots, and runs the protected-custody restore/continuity gate.
No production database, key, retention transaction, or deletion path is used.

Default: 100,000 synthetic events. Maximum: 1,000,000 events. A NAS target is
optional and must be a separate CIFS/SMB mount from local scratch.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import platform
import resource
import secrets
import sqlite3
import sys
import tempfile
import time
import types
from pathlib import Path
from typing import Iterator

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPOSITORY_ROOT / "src"))

# Import only the isolated storage modules. The application package initializer
# intentionally installs live runtime hooks and pulls unrelated service deps.
storage_package = types.ModuleType("assistx")
storage_package.__path__ = [str(REPOSITORY_ROOT / "src" / "assistx")]
storage_package.__package__ = "assistx"
sys.modules.setdefault("assistx", storage_package)

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from assistx.heavy_cold_tombstone import compact_partitioned_index_to_cold
from assistx.heavy_cold_tombstone_replica import replicate_cold_snapshot
from assistx.heavy_graph_archive import GraphSegmentArchive
from assistx.heavy_graph_delivery import _canonical as delivery_canonical, _envelope, _mac
from assistx.heavy_graph_restore import GraphArchiveReader
from assistx.heavy_graph_staging_sink import ExecutionGraphStagingSink
from assistx.heavy_partitioned_tombstone import PartitionedExactTombstoneIndex
from assistx.heavy_tombstone_continuity import (
    verify_inbox_archive_projection,
    verify_inbox_replica_handoff_from_custody,
)
from assistx.heavy_tombstone_witness import (
    PinnedWitnessKey,
    _canonical as witness_canonical,
    build_successor_payload,
    verify_signed_receipt,
)

ZERO = "0" * 64
OWNER = "benchmark-owner"
SOURCE_ID = "benchmark-source"
DESTINATION = "benchmark-graph-staging"
BATCH_EVENTS = 100
NAMESPACES = ("inbox_retired_event", "inbox_retired_task")


def _digest(key: bytes, domain: bytes, number: int) -> str:
    return hmac.new(key, domain + number.to_bytes(8, "big"), hashlib.sha256).hexdigest()


def _event(id_key: bytes, sequence: int) -> dict:
    task_number, phase = divmod(sequence, 3)
    task_ref = _digest(id_key, b"benchmark-task.v1\0", task_number)
    event = {
        "schema": "heavy-execution-transition.v1",
        "event_id": _digest(id_key, b"benchmark-event.v1\0", sequence),
        "task_ref": task_ref,
        "previous": (None, "queued", "running")[phase],
        "status": ("queued", "running", "completed")[phase],
        "observed_at": sequence + 1,
    }
    if phase == 2:
        event["artifact_ref"] = _digest(id_key, b"benchmark-artifact.v1\0", task_number)
        event["worker_receipt_count"] = 1
    return event


def _events(id_key: bytes, start: int, stop: int) -> list[dict]:
    return [_event(id_key, number) for number in range(start, stop)]


def _projected_keys(
    namespace: str,
    *,
    events: int,
    id_key: bytes,
    inbox_key: bytes,
    inbox_binding: str,
) -> Iterator[bytes]:
    if namespace == "inbox_retired_event":
        index_key = hmac.new(
            inbox_key,
            b"heavy-inbox-retired-event-index.v1\0" + bytes.fromhex(inbox_binding),
            hashlib.sha256,
        ).digest()
        for number in range(events):
            event_id = bytes.fromhex(
                _digest(id_key, b"benchmark-event.v1\0", number)
            )
            yield hmac.new(
                index_key, b"heavy-inbox-retired-event.v1\0" + event_id,
                hashlib.sha256,
            ).digest()
        return

    index_key = hmac.new(
        inbox_key,
        b"heavy-inbox-task-index.v1\0" + bytes.fromhex(inbox_binding),
        hashlib.sha256,
    ).digest()
    for task_number in range(events // 3):
        task_ref = bytes.fromhex(
            _digest(id_key, b"benchmark-task.v1\0", task_number)
        )
        yield hmac.new(
            index_key, b"heavy-inbox-task.v1\0" + task_ref, hashlib.sha256
        ).digest()


def _tree_bytes(root: Path) -> int:
    return sum(path.stat().st_size for path in root.rglob("*") if path.is_file())


def _available_bytes(path: Path) -> int:
    stats = os.statvfs(path)
    return stats.f_bavail * stats.f_frsize


def _mount_root(path: Path):
    for candidate in (path, *path.parents):
        if os.path.ismount(candidate):
            return candidate
    return None


def _mount_type(path: Path):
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
                    (r"\040", " "),
                    (r"\011", "\t"),
                    (r"\012", "\n"),
                    (r"\134", "\\"),
                ):
                    mount_text = mount_text.replace(escaped, literal)
                mount_point = Path(mount_text)
                if resolved == mount_point or mount_point in resolved.parents:
                    matches.append((len(str(mount_point)), right.split()[0]))
    except OSError:
        return None
    return max(matches)[1] if matches else None


def _io_pressure():
    result = {}
    try:
        for line in Path("/proc/pressure/io").read_text().splitlines():
            fields = line.split()
            result[fields[0]] = {
                key: float(value)
                for key, value in (item.split("=") for item in fields[1:] if "=" in item)
                if key.startswith("avg")
            }
    except OSError:
        return None
    return result


def _signed_genesis(
    *,
    namespace: str,
    binding: str,
    key_epoch: str,
    cold_audit: dict,
    replica_receipt_sha256: str,
    private_key: Ed25519PrivateKey,
    pinned_key: PinnedWitnessKey,
) -> bytes:
    payload = {
        "schema": "heavy-tombstone-checkpoint.v3",
        "namespace": namespace,
        "binding": binding,
        "key_epoch": key_epoch,
        "sequence": 0,
        "previous_receipt_sha256": None,
        "partition_count": 256,
        "tombstone_count": 0,
        "partition_counts": {
            f"{partition:02x}": cold_audit["partition_rows"].get(partition, 0)
            for partition in range(256)
        },
        "partition_roots_sha256": cold_audit["partition_roots_sha256"],
        "content_root_sha256": cold_audit["content_root_sha256"],
        "archive_cursor": 0,
        "archive_head_sha256": ZERO,
        "retention_cursor": 0,
        "retention_head_sha256": ZERO,
        "replica_receipt_sha256": replica_receipt_sha256,
        "cold_manifest_generation": cold_audit["manifest_generation"],
        "cold_manifest_sha256": cold_audit["manifest_sha256"],
    }
    unsigned = {
        "schema": "heavy-tombstone-witness-receipt.v1",
        "key_id": pinned_key.key_id,
        "payload": payload,
    }
    signature = private_key.sign(witness_canonical(unsigned))
    return witness_canonical({
        **unsigned,
        "signature": base64.b64encode(signature).decode("ascii"),
    })


def _run_namespace(
    namespace: str,
    *,
    events: int,
    id_key: bytes,
    inbox_key: bytes,
    inbox_binding: str,
    key_epoch: str,
    archive_reader: GraphArchiveReader,
    archive_anchor: dict,
    custody_root: Path,
    local_root: Path,
    replica_root: Path,
    replica_is_nas: bool,
    private_key: Ed25519PrivateKey,
    pinned_key: PinnedWitnessKey,
) -> dict:
    database = local_root / f"{namespace}.sqlite"
    cold_root = local_root / f"cold-{namespace}"
    connection = sqlite3.connect(
        database, timeout=30, isolation_level=None, cached_statements=512
    )
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("PRAGMA temp_store=FILE")
        connection.execute("PRAGMA cache_size=-16384")
        index = PartitionedExactTombstoneIndex(namespace)
        connection.execute("BEGIN IMMEDIATE")
        index.bind(connection, binding=inbox_binding)
        connection.commit()

        started = time.perf_counter()
        connection.execute("BEGIN")
        empty_cold = compact_partitioned_index_to_cold(
            cold_root, index, connection, key_epoch=key_epoch
        )
        connection.commit()
        empty_audit = empty_cold.audit()
        genesis_replica = replicate_cold_snapshot(
            cold_root, replica_root, namespace=namespace,
            binding=inbox_binding, key_epoch=key_epoch,
        )
        genesis_replica_seconds = time.perf_counter() - started

        genesis_raw = _signed_genesis(
            namespace=namespace,
            binding=inbox_binding,
            key_epoch=key_epoch,
            cold_audit=empty_audit,
            replica_receipt_sha256=genesis_replica.receipt_sha256,
            private_key=private_key,
            pinned_key=pinned_key,
        )
        current = verify_signed_receipt(genesis_raw, pinned_key=pinned_key)

        started = time.perf_counter()
        connection.execute("BEGIN IMMEDIATE")
        inserted = index.insert_many(
            connection,
            _projected_keys(
                namespace, events=events, id_key=id_key,
                inbox_key=inbox_key, inbox_binding=inbox_binding,
            ),
            batch_size=4096,
        )
        connection.commit()
        insert_seconds = time.perf_counter() - started
        expected_rows = events if namespace == "inbox_retired_event" else events // 3
        if inserted != expected_rows:
            raise RuntimeError(f"{namespace}: inserted {inserted}, expected {expected_rows}")

        started = time.perf_counter()
        connection.execute("BEGIN")
        cold = compact_partitioned_index_to_cold(
            cold_root, index, connection, key_epoch=key_epoch
        )
        connection.commit()
        compaction_seconds = time.perf_counter() - started
        candidate_audit = cold.audit()
        candidate_audit["retention_cursor"] = archive_anchor["cursor"]
        candidate_audit["retention_head_sha256"] = archive_anchor["head"]

        started = time.perf_counter()
        replica = replicate_cold_snapshot(
            cold_root, replica_root, namespace=namespace,
            binding=inbox_binding, key_epoch=key_epoch,
        )
        replication_seconds = time.perf_counter() - started

        candidate = build_successor_payload(
            current,
            namespace=namespace,
            binding=inbox_binding,
            key_epoch=key_epoch,
            index_audit=candidate_audit,
            archive_cursor=archive_anchor["cursor"],
            archive_head_sha256=archive_anchor["head"],
            replica_receipt_sha256=replica.receipt_sha256,
        )
        max_keys = max(1, expected_rows)
        started = time.perf_counter()
        projection = verify_inbox_archive_projection(
            archive_reader,
            candidate,
            inbox_binding=inbox_binding,
            inbox_key=inbox_key,
            inbox_source_id=SOURCE_ID,
            inbox_owner=OWNER,
            delivery_destination=DESTINATION,
            scratch_root=local_root,
            max_keys=max_keys,
        )
        projection_seconds = time.perf_counter() - started
        if projection.projected_keys != expected_rows:
            raise RuntimeError(f"{namespace}: archive projection cardinality mismatch")

        started = time.perf_counter()
        handoff = verify_inbox_replica_handoff_from_custody(
            genesis_raw,
            candidate,
            pinned_key=pinned_key,
            archive_reader=archive_reader,
            inbox_custody_root=custody_root,
            authorize_inbox=lambda source_id, owner, binding: (
                source_id == SOURCE_ID and owner == OWNER and binding == inbox_binding
            ),
            delivery_destination=DESTINATION,
            replica_root=replica_root,
            replica_id=replica.replica_id,
            scratch_root=local_root,
            max_keys=max_keys,
            max_replica_bytes=max(512 * 1024**2, replica.total_bytes * 2),
        )
        handoff_seconds = time.perf_counter() - started

        if (
            handoff.projection.projected_keys != expected_rows
            or handoff.continuity.previous_rows != 0
            or handoff.continuity.candidate_rows != expected_rows
            or handoff.continuity.added_rows != expected_rows
            or handoff.manifest_sha256 != cold.manifest_digest_sha256
        ):
            raise RuntimeError(f"{namespace}: restored handoff evidence mismatch")

        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise RuntimeError(f"{namespace}: SQLite integrity check failed")
        checkpoint = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if checkpoint[0] != 0:
            raise RuntimeError(f"{namespace}: WAL checkpoint remained busy")

        return {
            "namespace": namespace,
            "projected_keys": projection.projected_keys,
            "inserted_keys": inserted,
            "index_insert_seconds": round(insert_seconds, 6),
            "cold_compaction_seconds": round(compaction_seconds, 6),
            "genesis_replication_seconds": round(genesis_replica_seconds, 6),
            "candidate_replication_readback_seconds": round(replication_seconds, 6),
            "archive_projection_seconds": round(projection_seconds, 6),
            "full_replica_handoff_seconds": round(handoff_seconds, 6),
            "cold_generation": cold.manifest["generation"],
            "cold_manifest_sha256": cold.manifest_digest_sha256,
            "content_root_sha256": candidate_audit["content_root_sha256"],
            "genesis_replica_receipt_sha256": genesis_replica.receipt_sha256,
            "candidate_replica_id": replica.replica_id,
            "candidate_replica_receipt_sha256": replica.receipt_sha256,
            "candidate_replica_objects": replica.object_count,
            "candidate_replica_bytes": replica.total_bytes,
            "replica_target_is_nas": replica_is_nas,
            "continuity_verified": True,
            "archive_projection_verified": True,
            "restore_verified": True,
            "sqlite_integrity": integrity,
            "wal_checkpoint": list(checkpoint),
            "source_index_bytes": database.stat().st_size,
            "cold_snapshot_bytes": _tree_bytes(cold_root),
        }
    finally:
        connection.close()


def _run(events: int, scratch_dir: Path, replica_dir: Path | None, io_before) -> dict:
    inbox_key = secrets.token_bytes(32)
    source_key = secrets.token_bytes(32)
    archive_key = secrets.token_bytes(32)
    id_key = secrets.token_bytes(32)
    key_epoch = secrets.token_hex(32)
    inbox_binding = hmac.new(
        inbox_key,
        ("heavy-inbox.v1\n" + SOURCE_ID + "\n" + OWNER).encode(),
        hashlib.sha256,
    ).hexdigest()
    source_binding = _mac(
        source_key,
        "heavy-delivery-binding.v1",
        {"source": inbox_binding, "destination": DESTINATION},
    )
    authorize = lambda *_: True

    private_key = Ed25519PrivateKey.generate()
    public_bytes = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    pinned_key = PinnedWitnessKey(
        key_id="inbox-v3-benchmark",
        public_key_bytes=public_bytes,
        fingerprint_sha256=hashlib.sha256(public_bytes).hexdigest(),
    )

    with tempfile.TemporaryDirectory(prefix="assistx-inbox-v3-", dir=scratch_dir) as temp:
        local_root = Path(temp)
        custody_root = local_root / "inbox-custody"
        custody_root.mkdir(mode=0o700)
        (custody_root / "inbox.key").write_bytes(inbox_key)
        (custody_root / "inbox.key").chmod(0o600)
        identity = {
            "schema": "heavy-inbox-custody.v1",
            "source_id": SOURCE_ID,
            "owner": OWNER,
            "binding": inbox_binding,
            "key_epoch": key_epoch,
        }
        (custody_root / "inbox.identity.json").write_bytes(
            delivery_canonical(identity).encode()
        )
        (custody_root / "inbox.identity.json").chmod(0o600)

        staging_path = local_root / "staging.sqlite"
        sink = ExecutionGraphStagingSink(
            staging_path,
            binding=source_binding,
            key=source_key,
            authorize=authorize,
            max_events=max(100, events + 1),
        )

        ingest_started = time.perf_counter()
        for start in range(0, events, BATCH_EVENTS):
            stop = min(events, start + BATCH_EVENTS)
            batch_events = _events(id_key, start, stop)
            payload = {
                "binding": source_binding,
                "after": start,
                "through": stop,
                "events": batch_events,
            }
            sink.accept(_envelope(source_key, "heavy-graph-batch.v1", payload))
        staging_ingest_seconds = time.perf_counter() - ingest_started

        staging_audit_started = time.perf_counter()
        staging_audit = sink.audit_counts()
        staging_audit_seconds = time.perf_counter() - staging_audit_started
        if staging_audit["status"] != "verified":
            raise RuntimeError("synthetic graph staging audit failed")

        archive_root = local_root / "archive"
        archive_root.mkdir(mode=0o700)
        archive = GraphSegmentArchive(
            archive_root, source=sink, key=archive_key, authorize=authorize
        )
        archive_started = time.perf_counter()
        while True:
            result = archive.tick()
            if result["status"] == "idle":
                break
        archive_seal_seconds = time.perf_counter() - archive_started
        archive_audit_started = time.perf_counter()
        archive_anchor = archive.audit()
        archive_audit_seconds = time.perf_counter() - archive_audit_started
        reader = GraphArchiveReader(
            archive_root,
            source_binding=source_binding,
            source_key=source_key,
            key=archive_key,
            authorize=authorize,
            expected_cursor=archive_anchor["cursor"],
            expected_head=archive_anchor["head"],
        )
        reader_audit_started = time.perf_counter()
        reader_audit = reader.audit()
        archive_reader_audit_seconds = time.perf_counter() - reader_audit_started
        if reader_audit["cursor"] != events or reader_audit["head"] != archive_anchor["head"]:
            raise RuntimeError("archive reader audit differs from source archive")

        if replica_dir is None:
            replica_root = local_root / "replica-root"
            replica_root.mkdir(mode=0o700)
            replica_is_nas = False
            replica_mount_type = None
        else:
            replica_root = replica_dir
            replica_is_nas = True
            replica_mount_type = _mount_type(replica_root)

        namespace_results = []
        for namespace in NAMESPACES:
            namespace_results.append(
                _run_namespace(
                    namespace,
                    events=events,
                    id_key=id_key,
                    inbox_key=inbox_key,
                    inbox_binding=inbox_binding,
                    key_epoch=key_epoch,
                    archive_reader=reader,
                    archive_anchor=archive_anchor,
                    custody_root=custody_root,
                    local_root=local_root,
                    replica_root=replica_root,
                    replica_is_nas=replica_is_nas,
                    private_key=private_key,
                    pinned_key=pinned_key,
                )
            )

        return {
            "schema": "assistx.inbox-v3-archive-replica-benchmark.v1",
            "run_id": secrets.token_hex(12),
            "host": platform.node(),
            "platform": platform.platform(),
            "synthetic_only": True,
            "events": events,
            "terminal_tasks": events // 3,
            "archive_cursor": archive_anchor["cursor"],
            "archive_segments": archive_anchor["segments"],
            "archive_reader_batches": reader_audit["batches"],
            "archive_head_sha256": archive_anchor["head"],
            "staging_ingest_seconds": round(staging_ingest_seconds, 6),
            "staging_audit_seconds": round(staging_audit_seconds, 6),
            "archive_seal_seconds": round(archive_seal_seconds, 6),
            "archive_audit_seconds": round(archive_audit_seconds, 6),
            "archive_reader_audit_seconds": round(archive_reader_audit_seconds, 6),
            "staging_db_bytes": staging_path.stat().st_size,
            "archive_bytes": _tree_bytes(archive_root),
            "replica_target_is_nas": replica_is_nas,
            "replica_mount_type": replica_mount_type,
            "replica_target_path": str(replica_root) if replica_is_nas else None,
            "namespaces": namespace_results,
            "peak_rss_bytes": int(
                resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
                * (1 if sys.platform == "darwin" else 1024)
            ),
            "io_pressure_before": io_before,
            "io_pressure_after": _io_pressure(),
            "external_witness_anchored": False,
            "freshness_anchored": False,
            "source_owner_completeness_proven": False,
            "independent_admin_custody": False,
            "physical_power_loss_qualified": False,
            "production_retention_authorized": False,
            "production_deletion_performed": False,
            "replica_retained": replica_is_nas,
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--events", type=int, default=100_000)
    parser.add_argument("--scratch-dir", type=Path, default=Path("/tmp"))
    parser.add_argument("--replica-dir", type=Path)
    args = parser.parse_args()
    if not 3 <= args.events <= 1_000_000:
        parser.error("--events must be between 3 and 1,000,000")
    if not args.scratch_dir.is_absolute() or not args.scratch_dir.is_dir():
        parser.error("--scratch-dir must be an existing absolute local directory")
    local_required = max(1024**3, args.events * 8192)
    if _available_bytes(args.scratch_dir) < local_required:
        parser.error("insufficient local scratch headroom for v3 benchmark")
    if args.replica_dir is not None:
        if not args.replica_dir.is_absolute() or not args.replica_dir.is_dir():
            parser.error("--replica-dir must be an existing mounted directory")
        replica_mount = _mount_root(args.replica_dir)
        scratch_mount = _mount_root(args.scratch_dir)
        if replica_mount is None or replica_mount == scratch_mount:
            parser.error("--replica-dir must be on a mount separate from local scratch")
        if _mount_type(args.replica_dir) not in {"cifs", "smb3"}:
            parser.error("--replica-dir must reside on a CIFS/SMB NAS mount")
        replica_required = max(256 * 1024**2, args.events * 128)
        if _available_bytes(args.replica_dir) < replica_required:
            parser.error("insufficient NAS replica headroom")
    io_before = _io_pressure()
    report = _run(args.events, args.scratch_dir, args.replica_dir, io_before)
    report["scratch_free_bytes_after_cleanup"] = _available_bytes(args.scratch_dir)
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()
