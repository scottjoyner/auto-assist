#!/usr/bin/env python3
"""Resumable synthetic encrypted-NAS + paired-retention qualification.

Keys are passphrase-wrapped in an owner-only manifest on local persistent
storage. The NAS receives ciphertext only. No production graph or retention
grant is available to this benchmark.
"""
import argparse
import getpass
import hashlib
import json
import os
import resource
import sqlite3
import stat
import subprocess
import tempfile
import time
from pathlib import Path

from assistx.heavy_benchmark_custody import BenchmarkKeyCustody, is_local_persistent_path
from assistx.heavy_graph_archive import GraphSegmentArchive
from assistx.heavy_graph_delivery import GraphDelivery
from assistx.heavy_graph_encrypted_replica import (
    import_encrypted_replica,
    replicate_encrypted_archive_segment,
    validate_encrypted_replica_receipt,
    validate_encrypted_replica_segment_receipt,
    verify_encrypted_replica,
)
from assistx.heavy_graph_inbox import ExecutionProjectionInbox
from assistx.heavy_graph_restore import GraphArchiveReader, restore_archive
from assistx.heavy_graph_retention import audit_inbox_retention
from assistx.heavy_graph_staging_sink import ExecutionGraphStagingSink
from assistx.heavy_replica_retention import reclaim_replica_backed_pair
from assistx.heavy_staging_retention import audit_staging_retention
from assistx.heavy_task_queue import QueueUnavailable

_MAX_EVENTS = 1_080_000
_CUSTODY_FILE = ".benchmark-key-custody.json"


def validate_policy(root, replica, cycles, tasks_per_cycle):
    if not root.is_absolute() or not replica.is_absolute() or root.resolve() == replica.resolve():
        raise ValueError("independent absolute local and replica paths required")
    if (
        type(cycles) is not int or not 2 <= cycles <= 1200
        or type(tasks_per_cycle) is not int or not 34 <= tasks_per_cycle <= 300
        or cycles * tasks_per_cycle > 360000
        or cycles * tasks_per_cycle * 3 > _MAX_EVENTS
    ):
        raise ValueError("bounded synthetic benchmark policy")
    if root.exists() or replica.exists():
        raise ValueError("benchmark destinations must not already exist")


def _archive_checkpoint(archive):
    with archive._db() as connection:
        checkpoint = archive._checkpoint(connection)
        return {
            "cursor": checkpoint["cursor"],
            "head": checkpoint["head"],
            "segments": checkpoint["segments"],
        }


def _seal_to_cursor(archive, sink, *, cursor, source_binding, transport_key, archive_key, allow, check):
    while True:
        state = _archive_checkpoint(archive)
        if state["cursor"] == cursor:
            break
        if state["cursor"] > cursor:
            raise QueueUnavailable("archive is ahead of the inbox checkpoint")
        check()
        result = archive.tick()
        if result["status"] != "committed" or result["cursor"] <= state["cursor"]:
            raise QueueUnavailable("archive could not seal the committed staging suffix")
    state = _archive_checkpoint(archive)
    if state["cursor"] != cursor:
        raise QueueUnavailable("archive did not converge to the inbox checkpoint")
    reader = GraphArchiveReader(
        archive.root, source_binding=source_binding, source_key=transport_key,
        key=archive_key, authorize=allow,
        expected_cursor=state["cursor"], expected_head=state["head"],
    )
    return reader, state


def _replicate_and_retain(
    delivery, sink, reader, *, replica, replica_id, encryption_key, check,
    retention_authorizer=None, max_segments=1,
):
    copy_elapsed = [0.0]

    def authorize_replica(binding, path, rid, cursor, head):
        if (binding, path, rid, cursor, head) != (
            reader.source_binding, str(replica), replica_id, reader.cursor, reader.head,
        ):
            return False
        check()
        return True

    def authorize_retention(layer, who, where, archive_binding, cursor, head, replica_path, rid):
        if layer == "inbox":
            expected = (delivery.inbox.owner, str(delivery.inbox.path))
        elif layer == "staging":
            expected = (sink.binding, str(sink.path))
        else:
            return False
        if (
            (who, where) != expected
            or (archive_binding, cursor, head, replica_path, rid)
            != (reader.binding, reader.cursor, reader.head, str(replica), replica_id)
        ):
            return False
        check()
        if retention_authorizer is not None and retention_authorizer(
            layer, who, where, archive_binding, cursor, head, replica_path, rid,
        ) is not True:
            return False
        return True

    def segment_receipt_provider(after, previous, through, digest):
        check()
        started = time.monotonic()
        result = replicate_encrypted_archive_segment(
            reader, replica, after=after, previous=previous, replica_id=replica_id,
            encryption_key=encryption_key, authorize=authorize_replica,
        )
        copy_elapsed[0] += time.monotonic() - started
        if (result["through"], result["digest"]) != (through, digest):
            raise QueueUnavailable("encrypted segment readback differs from sealed archive")
        return result["receipt"]

    result = reclaim_replica_backed_pair(
        delivery, sink, reader, replica=replica, replica_id=replica_id,
        receipt=None, authorize_replica=authorize_replica,
        authorize_retention=authorize_retention, max_segments=max_segments,
        segment_receipt_provider=segment_receipt_provider,
        segment_receipt_validator=validate_encrypted_replica_segment_receipt,
        segment_receipt_context={"encryption_key": encryption_key},
    )
    attempts = 0
    while result["status"] == "partial" and attempts < 12:
        check()
        result = reclaim_replica_backed_pair(
            delivery, sink, reader, replica=replica, replica_id=replica_id,
            receipt=None, authorize_replica=authorize_replica,
            authorize_retention=authorize_retention, max_segments=100,
            segment_receipt_provider=segment_receipt_provider,
            segment_receipt_validator=validate_encrypted_replica_segment_receipt,
            segment_receipt_context={"encryption_key": encryption_key},
        )
        attempts += 1
    if result["status"] != "complete" or result["through"] != reader.cursor:
        raise QueueUnavailable("paired retention did not converge")
    with delivery.inbox._db() as connection:
        inbox_through = delivery.inbox._retention(connection)["through"]
    with sink._db() as connection:
        staging_through = sink._retention(connection)["through"]
    if inbox_through != staging_through or inbox_through != reader.cursor:
        raise QueueUnavailable("paired retention checkpoints disagree")
    return result, copy_elapsed[0]


def _drain_delivery(delivery, sink):
    while True:
        batch = delivery.pending(limit=100)
        if batch is None:
            return
        ack = sink.accept(batch)
        result = delivery.acknowledge(ack)
        if result["cursor"] != batch["payload"]["through"]:
            raise QueueUnavailable("destination ACK cursor mismatch")


def _ensure_sources_offline(root):
    pairs = (
        (root / "archive", root / "archive.offline"),
        (root / "staging.db", root / "staging.offline.db"),
        (root / "inbox.db", root / "inbox.offline.db"),
    )
    for source, offline in pairs:
        if source.exists() and offline.exists():
            raise QueueUnavailable("both online and offline benchmark source copies exist")
        if source.exists():
            source.rename(offline)
        elif not offline.exists():
            raise QueueUnavailable("benchmark source database missing during finalization")
    return True


def _write_report(root, report):
    path = root / "report.json"
    if path.exists() or path.is_symlink():
        raise QueueUnavailable("benchmark report already exists")
    fd, temporary = tempfile.mkstemp(prefix=".benchmark-report-", dir=root)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(report, stream, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _load_and_validate_report(root, final):
    path = root / "report.json"
    if not path.exists():
        return None
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1:
        raise QueueUnavailable("benchmark report custody invalid")
    report = json.loads(path.read_text(encoding="utf-8"))
    if (
        report.get("schema") != "heavy-encrypted-retention-scale-benchmark.v2"
        or report.get("synthetic_only") is not True
        or report.get("production_retention_authorized") is not False
        or report.get("transitions") != final["cursor"]
        or report.get("encrypted_receipt", {}).get("head") != final["head"]
        or report.get("restored_counts") != final["expected_restored_counts"]
    ):
        raise QueueUnavailable("existing benchmark report does not match custody checkpoint")
    return report


def _finish_finalization(custody, root, replica, *, check):
    final = custody.payload["final"]
    _ensure_sources_offline(root)
    existing = _load_and_validate_report(root, final)
    if existing is not None:
        custody.payload["phase"] = "complete"
        custody.payload["progress"]["active_started_at"] = None
        custody.save()
        return existing

    transport_key = custody.key("transport")
    archive_key = custody.key("archive")
    encryption_key = custody.key("encryption")
    replica_id = custody.payload["replica_id"]
    source_binding = final["source_binding"]
    cursor = final["cursor"]
    head = final["head"]

    def authorize_replica(binding, path, rid, requested_cursor, requested_head):
        if (binding, path, rid, requested_cursor, requested_head) != (
            source_binding, str(replica), replica_id, cursor, head,
        ):
            return False
        check()
        return True

    def authorize_import(binding, path, requested_cursor, requested_head):
        if (binding, path, requested_cursor, requested_head) != (
            source_binding, str(root / "imported"), cursor, head,
        ):
            return False
        check()
        return True

    started = time.monotonic()
    imported = import_encrypted_replica(
        replica, root / "imported", source_binding=source_binding,
        source_key=transport_key, key=archive_key, cursor=cursor, head=head,
        replica_id=replica_id, encryption_key=encryption_key,
        authorize=authorize_replica, authorize_import=authorize_import,
    )
    restored = restore_archive(
        imported, root / "restored.db",
        authorize=lambda binding, path: (
            binding == source_binding and path == str(root / "restored.db")
            and authorize_import(source_binding, str(root / "imported"), cursor, head)
        ),
        max_events=max(100, cursor),
    )
    restore_seconds = time.monotonic() - started
    if restored["cursor"] != cursor or restored["counts"] != final["expected_restored_counts"]:
        raise QueueUnavailable("source-independent restored graph mismatch")

    report = {
        "schema": "heavy-encrypted-retention-scale-benchmark.v2",
        "synthetic_only": True,
        "production_graph": False,
        "production_retention_authorized": False,
        "cycles": final["cycles"],
        "tasks_per_cycle": final["tasks_per_cycle"],
        "tasks": final["tasks"],
        "transitions": final["cursor"],
        "archive_segments": final["archive_segments"],
        "elapsed_seconds": final["elapsed_seconds"],
        "end_to_end_transitions_per_second": final["end_to_end_transitions_per_second"],
        "encrypted_replication_seconds_total": final["copy_total"],
        "paired_retention_seconds_total": final["retention_total"],
        "restore_seconds": restore_seconds,
        "archive_bytes": final["archive_bytes"],
        "encrypted_replica_bytes": final["encrypted_replica_bytes"],
        "encrypted_receipt": final["encrypted_receipt"],
        "source_database_bytes": final["source_database_bytes"],
        "replay_indexes": final["replay_indexes"],
        "graph_indexes": final["graph_indexes"],
        "inbox_retention_audit": final["inbox_retention_audit"],
        "staging_retention_audit": final["staging_retention_audit"],
        "staging_audit": final["staging_audit"],
        "restored_counts": restored["counts"],
        "source_unavailable_during_restore": True,
        "encryption_key_on_nas": False,
        "archive_key_on_nas": False,
        "transport_key_on_nas": False,
        "benchmark_keys_encrypted_local_only": True,
        "benchmark_resume_count": custody.payload["progress"]["resume_count"],
        "peak_rss_kib_linux": final["peak_rss_kib_linux"],
        "cycle_measurements": final["cycle_measurements"],
    }
    _write_report(root, report)
    custody.payload["phase"] = "complete"
    custody.payload["progress"]["active_started_at"] = None
    custody.save()
    return report


def _close_attempt(custody, phase):
    progress = custody.payload["progress"]
    started = progress["active_started_at"]
    if started is not None:
        progress["elapsed_seconds"] += max(0.0, time.time() - started)
    progress["active_started_at"] = None
    custody.payload["phase"] = phase
    custody.save()


def run(
    root, replica, *, cycles=10, tasks_per_cycle=300, guard=None,
    resume=False, passphrase=None, local_storage_check=is_local_persistent_path,
    retention_authorizer=None,
):
    root = Path(root)
    replica = Path(replica)
    if passphrase is None:
        raise ValueError("a passphrase is required for encrypted benchmark key custody")

    def check():
        if guard is not None and guard() is not True:
            raise RuntimeError("benchmark guard rejected run")

    if resume:
        check()
        if not root.is_dir() or not replica.is_dir():
            raise QueueUnavailable("resume requires the existing local root and NAS replica")
        custody = BenchmarkKeyCustody.load(
            root / _CUSTODY_FILE, root=root, replica=replica, cycles=cycles,
            tasks_per_cycle=tasks_per_cycle, passphrase=passphrase,
            local_storage_check=local_storage_check,
        )
        if custody.payload["phase"] == "complete":
            report = _load_and_validate_report(root, custody.payload["final"])
            if report is None:
                custody.close()
                raise QueueUnavailable("completed benchmark report is missing")
            custody.close()
            return report
        progress = custody.payload["progress"]
        now = time.time()
        if progress["active_started_at"] is not None:
            progress["elapsed_seconds"] += max(0.0, now - progress["active_started_at"])
        progress["active_started_at"] = now
        progress["resume_count"] += 1
        if custody.payload["phase"] != "finalizing":
            custody.payload["phase"] = "running"
        custody.save()
        if custody.payload["phase"] == "finalizing":
            try:
                report = _finish_finalization(custody, root, replica, check=check)
                custody.close()
                return report
            except BaseException:
                _close_attempt(custody, "finalizing")
                custody.close()
                raise
    else:
        validate_policy(root, replica, cycles, tasks_per_cycle)
        check()
        root.mkdir(mode=0o700, exist_ok=False)
        if local_storage_check(root) is not True:
            raise QueueUnavailable("benchmark output root is not local persistent storage")
        archive_root = root / "archive"
        archive_root.mkdir(mode=0o700)
        custody = BenchmarkKeyCustody.create(
            root / _CUSTODY_FILE, root=root, replica=replica, cycles=cycles,
            tasks_per_cycle=tasks_per_cycle, passphrase=passphrase,
            local_storage_check=local_storage_check,
        )
        try:
            replica.mkdir(mode=0o700, parents=True, exist_ok=False)
        except BaseException:
            custody.close()
            raise

    archive_root = root / "archive"
    allow = lambda *_: True
    owner_key = custody.key("owner")
    transport_key = custody.key("transport")
    archive_key = custody.key("archive")
    encryption_key = custody.key("encryption")
    seed = custody.payload["seed"]
    replica_id = custody.payload["replica_id"]
    capacity = tasks_per_cycle * 3
    source = "encrypted-scale-synthetic"
    destination = "encrypted-scale-synthetic"

    inbox = ExecutionProjectionInbox(
        root / "inbox.db", source_id=source, owner="fixture", key=owner_key,
        authorize=allow, max_events=capacity,
    )
    delivery = GraphDelivery(inbox, destination=destination, key=transport_key, authorize=allow)
    sink = ExecutionGraphStagingSink(
        root / "staging.db", binding=delivery.binding, key=transport_key,
        authorize=allow, max_events=capacity,
    )
    archive = GraphSegmentArchive(archive_root, source=sink, key=archive_key, authorize=allow)

    def tag(kind, number):
        return hashlib.sha256(f"{seed}:{kind}:{number}".encode()).hexdigest()

    try:
        check()
        _drain_delivery(delivery, sink)
        cursor = inbox.cursor()
        if cursor % 3:
            raise QueueUnavailable("synthetic inbox cursor is not task-aligned")
        if sink.health()["events"] != cursor:
            raise QueueUnavailable("inbox and staging cursors disagree after delivery recovery")

        # Recover an orphan archive segment, any unsealed committed suffix, and
        # a one-database retention lead before generating new synthetic work.
        reader, state = _seal_to_cursor(
            archive, sink, cursor=cursor, source_binding=sink.binding,
            transport_key=transport_key, archive_key=archive_key, allow=allow, check=check,
        )
        recovery_started = time.monotonic()
        recovered, recovery_copy = _replicate_and_retain(
            delivery, sink, reader, replica=replica, replica_id=replica_id,
            encryption_key=encryption_key, check=check,
            retention_authorizer=retention_authorizer, max_segments=100,
        )
        recovery_elapsed = time.monotonic() - recovery_started
        progress = custody.payload["progress"]
        progress["copy_total"] += recovery_copy
        progress["retention_total"] += max(0.0, recovery_elapsed - recovery_copy)
        completed_cycles = cursor // (tasks_per_cycle * 3)
        recorded_cycles = {item.get("cycle") for item in progress["cycle_reports"]}
        for completed in range(1, completed_cycles + 1):
            if completed not in recorded_cycles:
                progress["cycle_reports"].append({
                    "cycle": completed, "tasks": tasks_per_cycle,
                    "transitions": completed * tasks_per_cycle * 3,
                    "recovered_after_restart": True,
                    "timings_recovered": False,
                })
        progress["cycle_reports"].sort(key=lambda item: item["cycle"])
        progress["cursor"] = cursor
        progress["archive_cursor"] = state["cursor"]
        progress["retention_cursor"] = recovered["through"]
        custody.save()

        total_tasks = cycles * tasks_per_cycle
        task_index = cursor // 3
        cycle_reports = progress["cycle_reports"]
        while task_index < total_tasks:
            cycle = task_index // tasks_per_cycle
            cycle_end = min((cycle + 1) * tasks_per_cycle, total_tasks)
            ingest_started = time.monotonic()
            while task_index < cycle_end:
                check()
                end_task = min(task_index + 30, cycle_end)
                events = []
                for task in range(task_index, end_task):
                    for step, (previous, status) in enumerate((
                        (None, "queued"), ("queued", "running"), ("running", "completed"),
                    )):
                        event = {
                            "schema": "heavy-execution-transition.v1",
                            "event_id": tag("event", task * 3 + step),
                            "task_ref": tag("task", task),
                            "previous": previous,
                            "status": status,
                            "observed_at": 1700000000.0 + task + step / 10,
                        }
                        if status == "completed":
                            event.update(artifact_ref=tag("artifact", task), worker_receipt_count=1)
                        events.append(event)
                end_cursor = cursor + len(events)
                inbox.apply_page(cursor, {
                    "events": events, "next_after": end_cursor,
                    "has_more": False, "delivery": "requires_idempotent_destination_ack",
                })
                _drain_delivery(delivery, sink)
                cursor = end_cursor
                task_index = end_task
            ingest_seconds = time.monotonic() - ingest_started

            reader, state = _seal_to_cursor(
                archive, sink, cursor=cursor, source_binding=sink.binding,
                transport_key=transport_key, archive_key=archive_key, allow=allow, check=check,
            )
            retention_started = time.monotonic()
            retained, copy_seconds = _replicate_and_retain(
                delivery, sink, reader, replica=replica, replica_id=replica_id,
                encryption_key=encryption_key, check=check,
                retention_authorizer=retention_authorizer, max_segments=1,
            )
            cycle_elapsed = time.monotonic() - retention_started
            retention_seconds = max(0.0, cycle_elapsed - copy_seconds)
            health = sink.health()
            if health.get("hot_events") != 0 or health["events"] != cursor:
                raise QueueUnavailable("hot staging prefix not reclaimed")
            cycle_reports.append({
                "cycle": cycle + 1, "tasks": tasks_per_cycle, "transitions": cursor,
                "ingest_seconds": ingest_seconds,
                "encrypted_replication_seconds": copy_seconds,
                "paired_retention_seconds": retention_seconds,
                "archive_segments": state["segments"],
                "replica_bytes": sum(p.stat().st_size for p in replica.iterdir()),
            })
            progress["copy_total"] += copy_seconds
            progress["retention_total"] += retention_seconds
            progress["cursor"] = cursor
            progress["archive_cursor"] = state["cursor"]
            progress["retention_cursor"] = retained["through"]
            custody.save()

        check()
        archive_audit = archive.audit()
        final_reader = GraphArchiveReader(
            archive_root, source_binding=sink.binding, source_key=transport_key,
            key=archive_key, authorize=allow,
            expected_cursor=archive_audit["cursor"], expected_head=archive_audit["head"],
        )
        inbox_audit = audit_inbox_retention(delivery, final_reader, authorize=allow)
        staging_retention_audit = audit_staging_retention(sink, final_reader, authorize=allow)
        staging_audit = sink.audit_counts()
        if (
            archive_audit["cursor"] != cursor
            or inbox_audit["hot_payloads"] != 0
            or staging_retention_audit["hot_events"] != 0
            or staging_audit["status"] != "verified"
        ):
            raise QueueUnavailable("pre-recovery retention audit failed")

        check()
        last_receipt = verify_encrypted_replica(
            replica, source_binding=sink.binding, source_key=transport_key,
            key=archive_key, cursor=cursor, head=archive_audit["head"],
            replica_id=replica_id, encryption_key=encryption_key,
            authorize=lambda binding, path, rid, c, h: (
                binding == sink.binding and path == str(replica) and rid == replica_id
                and c == cursor and h == archive_audit["head"] and (check() is None)
            ),
        )
        validate_encrypted_replica_receipt(
            last_receipt, replica, source_binding=sink.binding, source_key=transport_key,
            key=archive_key, cursor=cursor, head=archive_audit["head"],
            replica_id=replica_id, encryption_key=encryption_key,
            authorize=lambda *_: check() is None,
        )

        def db_stats(path, table):
            with sqlite3.connect(path) as connection:
                rows = connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
                if columns == {"event_key"}:
                    key_bytes = connection.execute(f"SELECT coalesce(sum(length(event_key)),0) FROM {table}").fetchone()[0]
                elif columns == {"node_key"}:
                    key_bytes = connection.execute(f"SELECT coalesce(sum(length(node_key)),0) FROM {table}").fetchone()[0]
                elif columns == {"task_key"}:
                    key_bytes = connection.execute(f"SELECT coalesce(sum(length(task_key)),0) FROM {table}").fetchone()[0]
                elif columns == {"mac", "through", "digest"}:
                    key_bytes = connection.execute(f"SELECT coalesce(sum(length(mac)+length(digest)),0) FROM {table}").fetchone()[0]
                else:
                    raise RuntimeError("unexpected replay-index schema")
                page_size = connection.execute("PRAGMA page_size").fetchone()[0]
                pages = connection.execute("PRAGMA page_count").fetchone()[0]
                free = connection.execute("PRAGMA freelist_count").fetchone()[0]
                return {
                    "rows": rows, "key_payload_bytes": key_bytes,
                    "page_bytes": page_size * pages, "free_page_bytes": page_size * free,
                }

        replay_indexes = {
            "inbox_retired_event": db_stats(inbox.path, "inbox_retired_event"),
            "inbox_retired_task": db_stats(inbox.path, "inbox_retired_task"),
            "staging_retired_node": db_stats(sink.path, "staging_retired_node"),
            "staging_retired_task": db_stats(sink.path, "staging_retired_task"),
            "staging_retired_batch": db_stats(sink.path, "staging_retired_batch"),
        }

        def key_bytes(path, table, expression):
            with sqlite3.connect(path) as connection:
                return {
                    "rows": connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0],
                    "key_payload_bytes": connection.execute(
                        f"SELECT coalesce(sum({expression}),0) FROM {table}"
                    ).fetchone()[0],
                }

        graph_indexes = {
            "inbox_task": key_bytes(inbox.path, "inbox_task", "length(task_key)"),
            "staging_node": key_bytes(sink.path, "staging_node", "length(id)"),
            "staging_edge": key_bytes(sink.path, "staging_edge", "length(src)+length(dst)"),
        }
        source_bytes = {
            "inbox_db": inbox.path.stat().st_size,
            "staging_db": sink.path.stat().st_size,
            "archive_catalog": (archive_root / "catalog.db").stat().st_size,
            "archive_segments": sum(p.stat().st_size for p in archive_root.glob("segment-*.json")),
        }
        tasks = cycles * tasks_per_cycle
        expected = {
            "task": tasks, "transition": tasks * 3, "artifact": tasks,
            "edges": tasks * 4, "batches": cycles * ((tasks_per_cycle + 29) // 30),
        }
        elapsed = progress["elapsed_seconds"] + max(
            0.0, time.time() - progress["active_started_at"],
        )
        final = {
            "source_binding": sink.binding, "cursor": cursor,
            "head": archive_audit["head"], "cycles": cycles,
            "tasks_per_cycle": tasks_per_cycle, "tasks": tasks,
            "archive_segments": archive_audit["segments"],
            "elapsed_seconds": elapsed,
            "end_to_end_transitions_per_second": cursor / max(elapsed, 0.001),
            "copy_total": progress["copy_total"],
            "retention_total": progress["retention_total"],
            "archive_bytes": source_bytes["archive_segments"],
            "encrypted_replica_bytes": sum(p.stat().st_size for p in replica.iterdir()),
            "encrypted_receipt": last_receipt["payload"],
            "source_database_bytes": source_bytes,
            "replay_indexes": replay_indexes, "graph_indexes": graph_indexes,
            "inbox_retention_audit": inbox_audit,
            "staging_retention_audit": staging_retention_audit,
            "staging_audit": staging_audit,
            "expected_restored_counts": expected,
            "cycle_measurements": cycle_reports,
            "peak_rss_kib_linux": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
        }
        custody.payload["final"] = final
        _close_attempt(custody, "finalizing")
        report = _finish_finalization(custody, root, replica, check=check)
        custody.close()
        return report
    except BaseException:
        if custody.payload["phase"] == "running":
            try:
                _close_attempt(custody, "paused")
            except Exception:
                pass
        custody.close()
        raise


def _wait_for_guard_stability(guard, *, stable_seconds, poll_seconds, sleep_fn, clock_fn):
    stable_since = None
    waiting = False
    while True:
        if guard() is True:
            if stable_since is None:
                stable_since = clock_fn()
            if clock_fn() - stable_since >= stable_seconds:
                if waiting:
                    print("GUARD_PASS: continuous stability window satisfied", flush=True)
                return
        else:
            stable_since = None
            if not waiting:
                print("GUARD_HOLD: waiting for pressure and NAS guard", flush=True)
                waiting = True
        sleep_fn(poll_seconds)


def run_with_guard_retry(
    root,
    replica,
    *,
    cycles,
    tasks_per_cycle,
    passphrase,
    guard,
    resume=False,
    stable_seconds=300,
    poll_seconds=60,
    sleep_fn=time.sleep,
    clock_fn=time.monotonic,
    run_fn=run,
    local_storage_check=is_local_persistent_path,
):
    """Keep the passphrase in memory and resume after durable guard pauses."""
    if not callable(guard):
        raise ValueError("guard retry requires an explicit guard")
    if type(stable_seconds) is not int or not 0 <= stable_seconds <= 86400:
        raise ValueError("guard stability window must be between 0 and 86400 seconds")
    if type(poll_seconds) is not int or not 1 <= poll_seconds <= 3600:
        raise ValueError("guard poll interval must be between 1 and 3600 seconds")

    root = Path(root)
    manifest = root / ".benchmark-key-custody.json"
    current_resume = resume
    if stable_seconds:
        print(
            f"WAITING_FOR_GUARD: require {stable_seconds}s of continuous PASS",
            flush=True,
        )
    while True:
        _wait_for_guard_stability(
            guard, stable_seconds=stable_seconds, poll_seconds=poll_seconds,
            sleep_fn=sleep_fn, clock_fn=clock_fn,
        )
        try:
            return run_fn(
                root, replica, cycles=cycles, tasks_per_cycle=tasks_per_cycle,
                passphrase=passphrase, guard=guard, resume=current_resume,
                local_storage_check=local_storage_check,
            )
        except RuntimeError as exc:
            if str(exc) != "benchmark guard rejected run":
                raise
            current_resume = manifest.is_file()
            state = "existing durable checkpoint" if current_resume else "before initial checkpoint"
            print(
                f"BENCHMARK_GUARD_HOLD: {state} preserved; waiting for "
                f"{stable_seconds}s of continuous guard PASS",
                flush=True,
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-root", type=Path, required=True)
    parser.add_argument("--replica", type=Path, required=True)
    parser.add_argument("--cycles", type=int, default=10)
    parser.add_argument("--tasks-per-cycle", type=int, default=300)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--require-x1-pressure-pass", action="store_true")
    parser.add_argument("--require-nas-cifs", action="store_true")
    parser.add_argument("--wait-for-guard", action="store_true")
    parser.add_argument("--guard-stable-seconds", type=int, default=300)
    parser.add_argument("--guard-poll-seconds", type=int, default=60)
    args = parser.parse_args()
    os.umask(0o077)
    if args.wait_for_guard and not (args.require_x1_pressure_pass or args.require_nas_cifs):
        parser.error("--wait-for-guard requires at least one guard")
    if not 0 <= args.guard_stable_seconds <= 86400:
        parser.error("--guard-stable-seconds must be between 0 and 86400")
    if not 1 <= args.guard_poll_seconds <= 3600:
        parser.error("--guard-poll-seconds must be between 1 and 3600")

    guard_cache = {"checked_at": float("-inf"), "ok": False}

    def guard():
        now = time.monotonic()
        if now - guard_cache["checked_at"] < 5:
            return guard_cache["ok"]
        ok = True
        if args.require_x1_pressure_pass:
            try:
                pressure = subprocess.run(
                    ["/usr/bin/python3", "/home/scott/.local/libexec/fleet-launch-pressure-guard-v1.py"],
                    capture_output=True, text=True, timeout=5,
                )
                ok = (
                    pressure.returncode == 0
                    and pressure.stdout.strip() == "FLEET_LAUNCH_PASS"
                )
            except (OSError, subprocess.TimeoutExpired):
                ok = False
        if ok and args.require_nas_cifs:
            try:
                mount = subprocess.run(
                    ["findmnt", "-n", "-o", "TARGET,SOURCE,FSTYPE", "-T", str(args.replica.parent)],
                    capture_output=True, text=True, timeout=5,
                )
                lines = [line.split() for line in mount.stdout.splitlines() if line.strip()]
                ok = (
                    mount.returncode == 0 and bool(lines)
                    and lines[-1] == ["/nas", "//192.168.1.202/fileserver", "cifs"]
                )
            except (OSError, subprocess.TimeoutExpired):
                ok = False
        guard_cache.update(checked_at=now, ok=ok)
        return ok

    passphrase = getpass.getpass("Benchmark custody passphrase: ")
    if not args.resume and getpass.getpass("Confirm benchmark custody passphrase: ") != passphrase:
        raise SystemExit("Passphrases did not match")
    run_kwargs = {
        "cycles": args.cycles,
        "tasks_per_cycle": args.tasks_per_cycle,
        "guard": guard if args.require_x1_pressure_pass or args.require_nas_cifs else None,
        "resume": args.resume,
        "passphrase": passphrase,
    }
    if args.wait_for_guard:
        report = run_with_guard_retry(
            args.output_root, args.replica, **run_kwargs,
            stable_seconds=args.guard_stable_seconds,
            poll_seconds=args.guard_poll_seconds,
        )
    else:
        report = run(args.output_root, args.replica, **run_kwargs)
    print(json.dumps(report, sort_keys=True))
