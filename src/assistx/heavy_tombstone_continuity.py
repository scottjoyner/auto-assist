"""Exact append-only evidence verification for a witness-side CAS boundary.

A rising count and a different root alone cannot prove set inclusion. This
verifier recomputes both signed/proposed partition inventories while streaming
the old set as a subset of the new one. It does not sign, publish, authorize
retention, verify archive custody, or establish independent administration.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import sqlite3
import stat
import tempfile
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .heavy_cold_tombstone_replica import VerifiedColdReplica
from .heavy_graph_delivery import _canonical as _archive_canonical, _mac
from .heavy_graph_restore import GraphArchiveReader
from .heavy_task_queue import QueueUnavailable
from .heavy_tombstone_witness import (
    PinnedWitnessKey,
    _canonical,
    _validate_payload,
    _validate_successor,
    build_successor_payload_from_verified_replica,
    verify_signed_receipt,
)

PartitionReader = Callable[[int], Iterable[bytes]]


@dataclass(frozen=True)
class ExactContinuityEvidence:
    previous_receipt_sha256: str
    candidate_payload_sha256: str
    candidate_payload_json: bytes
    previous_rows: int
    candidate_rows: int
    added_rows: int


def _verified_partition(
    reader: PartitionReader,
    partition: int,
    payload: Mapping[str, Any],
) -> Iterator[bytes]:
    """Yield strictly ordered keys and check the committed root at exhaustion."""
    label = f"{partition:02x}"
    expected = payload["partition_counts"][label]
    expected_root = payload["partition_roots_sha256"][label]
    digest = hashlib.sha256()
    digest.update(b"heavy-exact-tombstone-partition.v1\0")
    digest.update(payload["namespace"].encode("ascii"))
    digest.update(bytes.fromhex(payload["binding"]))
    digest.update(bytes((partition,)))
    previous = None
    count = 0
    for item in reader(partition):
        if (
            type(item) is not bytes
            or len(item) != 32
            or item[0] != partition
            or (previous is not None and item <= previous)
        ):
            raise QueueUnavailable("continuity evidence key ordering or shape invalid")
        count += 1
        if count > expected:
            raise QueueUnavailable("continuity evidence count exceeds commitment")
        digest.update(item)
        previous = item
        yield item
    if count != expected or digest.hexdigest() != expected_root:
        raise QueueUnavailable("continuity evidence count or root mismatch")


def verify_exact_set_successor(
    previous_receipt_raw: bytes,
    candidate_payload: Mapping[str, Any],
    *,
    pinned_key: PinnedWitnessKey,
    previous_partition: PartitionReader,
    candidate_partition: PartitionReader,
) -> ExactContinuityEvidence:
    """Prove inclusion against a signed previous receipt and exact new proposal.

    Readers must expose independently obtained, stable evidence in sorted
    partition order. Every stream is consumed to exhaustion on success.
    This checks the actual keys, not a caller-provided audit or count.

    The returned canonical payload is the only proposal that was checked.
    An external witness must use its exact bytes and predecessor digest in a
    durable CAS, and independently check archive/replica/manifest custody.
    It must not treat this object as a signed receipt or authorization grant.
    """
    current = verify_signed_receipt(previous_receipt_raw, pinned_key=pinned_key)
    candidate = _validate_successor(current, candidate_payload)
    canonical = _canonical(candidate)
    # Freeze the input before invoking readers supplied by the caller.
    candidate = _validate_successor(current, json.loads(canonical))
    old = current.payload
    try:
        for partition in range(256):
            before = _verified_partition(previous_partition, partition, old)
            after = _verified_partition(candidate_partition, partition, candidate)
            try:
                required = next(before, None)
                for item in after:
                    if required is not None and item > required:
                        raise QueueUnavailable(
                            "continuity evidence removed a prior tombstone"
                        )
                    if required == item:
                        required = next(before, None)
                if required is not None:
                    raise QueueUnavailable(
                        "continuity evidence removed a prior tombstone"
                    )
            finally:
                before.close()
                after.close()
    except QueueUnavailable:
        raise
    except Exception as exc:
        raise QueueUnavailable("continuity evidence reader unavailable") from exc

    return ExactContinuityEvidence(
        previous_receipt_sha256=current.digest_sha256,
        candidate_payload_sha256=hashlib.sha256(canonical).hexdigest(),
        candidate_payload_json=canonical,
        previous_rows=old["tombstone_count"],
        candidate_rows=candidate["tombstone_count"],
        added_rows=candidate["tombstone_count"] - old["tombstone_count"],
    )



@dataclass(frozen=True)
class VerifiedReplicaSuccessor:
    """Exact immutable bytes that passed continuity and replica binding checks."""

    continuity: ExactContinuityEvidence
    payload_json: bytes
    payload_sha256: str


def verify_and_build_replica_successor(
    previous_receipt_raw: bytes,
    candidate_payload: Mapping[str, Any],
    *,
    pinned_key: PinnedWitnessKey,
    previous_partition: PartitionReader,
    candidate_partition: PartitionReader,
    index_audit: Mapping[str, Any],
    archive_cursor: int,
    archive_head_sha256: str,
    replica: VerifiedColdReplica,
) -> VerifiedReplicaSuccessor:
    """Combine exact-set continuity and verified-replica binding before handoff.

    This client-side gate freezes the exact proposed payload, proves that every
    prior key exists in the candidate partition streams, and independently
    rebuilds the successor from the supplied exact cold audit and verified
    replica result. The rebuilt canonical bytes must exactly equal the proposal
    that passed continuity.

    This does not verify source-owner archive completeness or create an
    independent witness. The witness service must repeat continuity using
    witness-owned readers and independently validate archive and replica
    custody before durable CAS and signing.
    """
    current = verify_signed_receipt(previous_receipt_raw, pinned_key=pinned_key)
    continuity = verify_exact_set_successor(
        previous_receipt_raw,
        candidate_payload,
        pinned_key=pinned_key,
        previous_partition=previous_partition,
        candidate_partition=candidate_partition,
    )
    frozen_candidate = json.loads(continuity.candidate_payload_json)
    if (
        frozen_candidate["archive_cursor"] != archive_cursor
        or frozen_candidate["archive_head_sha256"] != archive_head_sha256
    ):
        raise QueueUnavailable("archive evidence differs from continuity proposal")

    rebuilt = build_successor_payload_from_verified_replica(
        current,
        namespace=current.payload["namespace"],
        binding=current.payload["binding"],
        key_epoch=current.payload["key_epoch"],
        index_audit=index_audit,
        archive_cursor=archive_cursor,
        archive_head_sha256=archive_head_sha256,
        replica=replica,
    )
    rebuilt_json = _canonical(rebuilt)
    if rebuilt_json != continuity.candidate_payload_json:
        raise QueueUnavailable(
            "replica-bound checkpoint differs from exact continuity proposal"
        )
    return VerifiedReplicaSuccessor(
        continuity=continuity,
        payload_json=rebuilt_json,
        payload_sha256=hashlib.sha256(rebuilt_json).hexdigest(),
    )


def _verify_archive_boundaries(
    reader: GraphArchiveReader,
    previous: Mapping[str, Any],
    candidate: Mapping[str, Any],
) -> tuple[int, str, int]:
    """Check both checkpoints against actual authenticated sealed boundaries."""
    required: dict[int, str] = {0: "0" * 64}
    for payload in (previous, candidate):
        for cursor_field, head_field in (
            ("archive_cursor", "archive_head_sha256"),
            ("retention_cursor", "retention_head_sha256"),
        ):
            cursor, head = payload[cursor_field], payload[head_field]
            if cursor in required and required[cursor] != head:
                raise QueueUnavailable("conflicting archive boundary commitments")
            required[cursor] = head
    if (candidate["archive_cursor"], candidate["archive_head_sha256"]) != (
        reader.cursor, reader.head
    ):
        raise QueueUnavailable("archive evidence differs from continuity proposal")
    cursor, head, segments = 0, "0" * 64, 0
    seen = {0}
    for batches in reader.segments():
        payload = reader._payload(cursor, head, batches)
        envelope = {
            "payload": payload,
            "mac": _mac(reader.key, "heavy-archive-segment.v1", payload),
        }
        head = hashlib.sha256(_archive_canonical(envelope).encode()).hexdigest()
        cursor = payload["through"]
        segments += 1
        if cursor in required:
            if required[cursor] != head:
                raise QueueUnavailable("authenticated archive boundary digest mismatch")
            seen.add(cursor)
    if (cursor, head) != (reader.cursor, reader.head):
        raise QueueUnavailable("authenticated archive prefix incomplete")
    if not required.keys() <= seen:
        raise QueueUnavailable("retention or archive cursor is not a sealed boundary")
    return cursor, head, segments


def verify_and_build_replica_successor_from_custodied_archive(
    previous_receipt_raw: bytes,
    candidate_payload: Mapping[str, Any],
    *,
    pinned_key: PinnedWitnessKey,
    previous_partition: PartitionReader,
    candidate_partition: PartitionReader,
    index_audit: Mapping[str, Any],
    archive_reader: GraphArchiveReader,
    replica: VerifiedColdReplica,
) -> VerifiedReplicaSuccessor:
    """Bind replica continuity to a fully audited, separately anchored archive.

    archive_reader must be a GraphArchiveReader opened from independently
    pinned archive custody (for example, open_custodied_reader()). Its complete
    trusted prefix is audited before and after the key/replica handoff.
    Both checkpoints must name actual sealed archive and retention boundaries.
    This does not establish an archive-to-tombstone key mapping. The
    witness service must still independently fetch and validate this evidence;
    this client wrapper does not prove source-owner completeness or admin
    separation.
    """
    if not isinstance(archive_reader, GraphArchiveReader):
        raise QueueUnavailable("custodied graph archive reader required")
    current = verify_signed_receipt(previous_receipt_raw, pinned_key=pinned_key)
    frozen = json.loads(_canonical(_validate_successor(current, candidate_payload)))
    before = _verify_archive_boundaries(archive_reader, current.payload, frozen)
    verified = verify_and_build_replica_successor(
        previous_receipt_raw,
        frozen,
        pinned_key=pinned_key,
        previous_partition=previous_partition,
        candidate_partition=candidate_partition,
        index_audit=index_audit,
        archive_cursor=before[0],
        archive_head_sha256=before[1],
        replica=replica,
    )
    after = _verify_archive_boundaries(archive_reader, current.payload, frozen)
    if after != before:
        raise QueueUnavailable("custodied archive changed during checkpoint handoff")
    return verified



@dataclass(frozen=True)
class StagingArchiveProjectionEvidence:
    payload_sha256: str
    archive_cursor: int
    retention_cursor: int
    projected_keys: int


def verify_staging_archive_projection(
    archive_reader: GraphArchiveReader,
    candidate_payload: Mapping[str, Any],
    *,
    scratch_root: Path,
    max_keys: int,
) -> StagingArchiveProjectionEvidence:
    """Re-derive the retired staging-node set from the authenticated archive.

    Only staging_retired_node is supported. Its binding and HMAC derivation
    are directly tied to the graph archive transport identity. The inbox
    namespaces use a different key/binding and must not reuse this verifier.

    A bounded, disposable disk-backed sort avoids keeping the historical
    key set in Python memory. This reads the archive without modifying it;
    it does not establish source-owner completeness or authorize retirement.
    """
    candidate = _validate_payload(json.loads(_canonical(dict(candidate_payload))))
    if (
        not isinstance(archive_reader, GraphArchiveReader)
        or candidate["namespace"] != "staging_retired_node"
        or candidate["binding"] != archive_reader.source_binding
        or (candidate["archive_cursor"], candidate["archive_head_sha256"])
        != (archive_reader.cursor, archive_reader.head)
    ):
        raise QueueUnavailable("staging archive projection identity mismatch")
    if (
        type(max_keys) is not int
        or max_keys < 0
        or candidate["tombstone_count"] > max_keys
    ):
        raise QueueUnavailable("staging archive projection key limit exceeded")
    root = Path(scratch_root)
    if not root.is_absolute() or not root.is_dir() or root.is_symlink():
        raise QueueUnavailable("staging archive projection scratch unavailable")

    retired_key = hmac.new(
        archive_reader.source_key,
        b"heavy-staging-retired-node-index.v1\0"
        + bytes.fromhex(candidate["binding"]),
        hashlib.sha256,
    ).digest()

    def derive(node_id: str) -> bytes:
        return hmac.new(
            retired_key,
            b"heavy-staging-retired-node.v1\0" + node_id.encode(),
            hashlib.sha256,
        ).digest()

    cursor, head = 0, "0" * 64
    boundary_seen = candidate["retention_cursor"] == 0
    count = 0
    try:
        with tempfile.TemporaryDirectory(prefix="assistx-archive-proof-", dir=root) as work:
            conn = sqlite3.connect(Path(work) / "keys.sqlite")
            try:
                conn.execute("PRAGMA cache_size=-8192")
                conn.execute("PRAGMA temp_store=FILE")
                conn.execute("CREATE TABLE keys (key BLOB PRIMARY KEY) WITHOUT ROWID")
                for batches in archive_reader.segments():
                    segment = archive_reader._payload(cursor, head, batches)
                    head = hashlib.sha256(_archive_canonical({
                        "payload": segment,
                        "mac": _mac(archive_reader.key, "heavy-archive-segment.v1", segment),
                    }).encode()).hexdigest()
                    for batch in batches:
                        for event in batch["payload"]["events"]:
                            cursor += 1
                            if cursor > candidate["retention_cursor"]:
                                continue
                            keys = [derive("transition:" + event["event_id"])]
                            if "artifact_ref" in event:
                                keys.append(derive("artifact:" + event["artifact_ref"]))
                            count += len(keys)
                            if count > candidate["tombstone_count"]:
                                raise QueueUnavailable("archive projection exceeds committed key count")
                            conn.executemany("INSERT INTO keys VALUES(?)", ((key,) for key in keys))
                    if cursor == candidate["retention_cursor"]:
                        if head != candidate["retention_head_sha256"]:
                            raise QueueUnavailable("archive projection retention digest mismatch")
                        boundary_seen = True
                if not boundary_seen or (cursor, head) != (
                    candidate["archive_cursor"], candidate["archive_head_sha256"]
                ):
                    raise QueueUnavailable("archive projection sealed boundary mismatch")
                if count != candidate["tombstone_count"]:
                    raise QueueUnavailable("archive projection key count mismatch")
                conn.commit()

                def partition_reader(partition: int) -> Iterator[bytes]:
                    lower = bytes((partition,)) + b"\0" * 31
                    if partition < 255:
                        upper = bytes((partition + 1,)) + b"\0" * 31
                        rows = conn.execute(
                            "SELECT key FROM keys WHERE key>=? AND key<? ORDER BY key",
                            (lower, upper),
                        )
                    else:
                        rows = conn.execute(
                            "SELECT key FROM keys WHERE key>=? ORDER BY key", (lower,)
                        )
                    try:
                        for row in rows:
                            yield row[0]
                    finally:
                        rows.close()

                for partition in range(256):
                    for _ in _verified_partition(partition_reader, partition, candidate):
                        pass
            finally:
                conn.close()
    except QueueUnavailable:
        raise
    except (OSError, sqlite3.Error) as exc:
        raise QueueUnavailable("staging archive projection unavailable or duplicate key") from exc

    return StagingArchiveProjectionEvidence(
        payload_sha256=hashlib.sha256(_canonical(candidate)).hexdigest(),
        archive_cursor=cursor,
        retention_cursor=candidate["retention_cursor"],
        projected_keys=count,
    )


@dataclass(frozen=True)
class VerifiedStagingReplicaHandoff:
    continuity: ExactContinuityEvidence
    projection: StagingArchiveProjectionEvidence
    replica_receipt_sha256: str
    manifest_sha256: str


def verify_staging_replica_handoff(
    previous_receipt_raw: bytes,
    candidate_payload: Mapping[str, Any],
    *,
    pinned_key: PinnedWitnessKey,
    archive_reader: GraphArchiveReader,
    replica_root: Path,
    replica_id: str,
    scratch_root: Path,
    max_keys: int,
    max_replica_bytes: int,
) -> VerifiedStagingReplicaHandoff:
    """Read-only staging evidence gate using actual replica bytes.

    The caller supplies custodian-controlled archive and replica locations.
    No client audit, replica-result object, or partition callback is accepted.
    The signed predecessor must already have a cold manifest. Enrollment,
    upstream completeness, key-epoch policy, external CAS and administrative
    independence are separate obligations. This function never signs or grants
    retention. Candidate digests are commitments, not freshness anchors.
    """
    from .heavy_cold_tombstone import (
        ColdTombstoneSnapshot,
        _canonical as cold_canonical,
        _read_regular_file,
        _strict_json as cold_json,
        _validate_manifest,
    )
    from .heavy_cold_tombstone_replica import _load_receipt, restore_cold_replica
    from .heavy_tombstone_witness import (
        build_successor_payload,
        verify_index_audit_matches_receipt,
    )

    current = verify_signed_receipt(previous_receipt_raw, pinned_key=pinned_key)
    old = current.payload
    proposed = json.loads(_canonical(_validate_successor(current, candidate_payload)))
    if (
        not isinstance(archive_reader, GraphArchiveReader)
        or proposed["namespace"] != "staging_retired_node"
        or proposed["binding"] != archive_reader.source_binding
        or old["cold_manifest_sha256"] is None
        or proposed["cold_manifest_sha256"] is None
    ):
        raise QueueUnavailable("staging handoff requires enrolled cold archive identity")
    if (
        type(max_keys) is not int
        or max_keys < 0
        or proposed["tombstone_count"] > max_keys
        or type(max_replica_bytes) is not int
        or max_replica_bytes <= 0
    ):
        raise QueueUnavailable("staging handoff capacity limit exceeded")
    root = Path(scratch_root)
    source = Path(replica_root)
    if not root.is_absolute() or not source.is_absolute() or root.is_symlink() or not root.is_dir():
        raise QueueUnavailable("staging handoff scratch or replica root invalid")

    raw, receipt = _load_receipt(source, replica_id)
    if (
        hashlib.sha256(raw).hexdigest() != proposed["replica_receipt_sha256"]
        or receipt["manifest_sha256"] != proposed["cold_manifest_sha256"]
        or receipt["total_bytes"] > max_replica_bytes
    ):
        raise QueueUnavailable("staging handoff replica commitment or byte limit mismatch")

    before = _verify_archive_boundaries(archive_reader, old, proposed)
    try:
        with tempfile.TemporaryDirectory(prefix="assistx-staging-handoff-", dir=root) as work:
            restored = restore_cold_replica(
                source, replica_id, Path(work) / "restored",
                expected_manifest_sha256=proposed["cold_manifest_sha256"],
                expected_receipt_sha256=proposed["replica_receipt_sha256"],
            )
            manifest = restored.manifest
            for field in ("namespace", "binding", "key_epoch"):
                if manifest[field] != proposed[field]:
                    raise QueueUnavailable("staging handoff manifest identity mismatch")
            if manifest["generation"] == old["cold_manifest_generation"]:
                if restored.manifest_digest_sha256 != old["cold_manifest_sha256"]:
                    raise QueueUnavailable("staging handoff predecessor manifest mismatch")
                previous = restored
            else:
                if manifest["previous_manifest_sha256"] != old["cold_manifest_sha256"]:
                    raise QueueUnavailable("staging handoff predecessor manifest mismatch")
                previous_raw = _read_regular_file(
                    restored.root / "manifests" / (old["cold_manifest_sha256"] + ".json"),
                    immutable=True, max_bytes=262144,
                )
                previous_manifest = _validate_manifest(cold_json(previous_raw))
                if (
                    hashlib.sha256(previous_raw).hexdigest() != old["cold_manifest_sha256"]
                    or cold_canonical(previous_manifest) != previous_raw
                    or previous_manifest["key_epoch"] != old["key_epoch"]
                ):
                    raise QueueUnavailable("staging handoff predecessor manifest invalid")
                previous = ColdTombstoneSnapshot(
                    restored.root, previous_manifest, old["cold_manifest_sha256"]
                )
            old_audit = dict(previous.audit(),
                retention_cursor=old["retention_cursor"],
                retention_head_sha256=old["retention_head_sha256"])
            verify_index_audit_matches_receipt(old_audit, current)
            audit = dict(restored.audit(),
                retention_cursor=proposed["retention_cursor"],
                retention_head_sha256=proposed["retention_head_sha256"])
            rebuilt = build_successor_payload(
                current, namespace=proposed["namespace"], binding=proposed["binding"],
                key_epoch=proposed["key_epoch"], index_audit=audit,
                archive_cursor=before[0], archive_head_sha256=before[1],
                replica_receipt_sha256=proposed["replica_receipt_sha256"],
            )
            if _canonical(rebuilt) != _canonical(proposed):
                raise QueueUnavailable("staging handoff restored audit differs from proposal")
            continuity = verify_exact_set_successor(
                previous_receipt_raw, proposed, pinned_key=pinned_key,
                previous_partition=previous.iter_partition,
                candidate_partition=restored.iter_partition,
            )
            projection = verify_staging_archive_projection(
                archive_reader, proposed, scratch_root=Path(work), max_keys=max_keys,
            )
            if projection.payload_sha256 != continuity.candidate_payload_sha256:
                raise QueueUnavailable("staging handoff evidence payload mismatch")
            if _verify_archive_boundaries(archive_reader, old, proposed) != before:
                raise QueueUnavailable("staging handoff archive changed")
    except QueueUnavailable:
        raise
    except (OSError, sqlite3.Error) as exc:
        raise QueueUnavailable("staging replica handoff unavailable") from exc

    return VerifiedStagingReplicaHandoff(
        continuity=continuity, projection=projection,
        replica_receipt_sha256=proposed["replica_receipt_sha256"],
        manifest_sha256=proposed["cold_manifest_sha256"],
    )


@dataclass(frozen=True)
class InboxArchiveProjectionEvidence:
    payload_sha256: str
    archive_cursor: int
    archive_head_sha256: str
    archive_segments: int
    retention_cursor: int
    projected_keys: int
    namespace: str


def verify_inbox_archive_projection(
    archive_reader: GraphArchiveReader,
    candidate_payload: Mapping[str, Any],
    *,
    inbox_binding: str,
    inbox_key: bytes,
    inbox_source_id: str,
    inbox_owner: str,
    delivery_destination: str,
    scratch_root: Path,
    max_keys: int,
    previous_payload: Mapping[str, Any] | None = None,
) -> InboxArchiveProjectionEvidence:
    """Re-derive inbox replay tombstones and all signed archive boundaries.

    GraphArchiveReader already validates segment MACs, source-batch MACs,
    event schemas, event ordering, and the complete archive chain. This
    projection consumes its verified segment digests directly rather than
    serializing and hashing each segment a second time. Keys are inserted in
    bounded batches into a private disk-backed SQLite proof store.
    """
    from .heavy_graph_delivery import _mac as delivery_mac
    from .heavy_graph_inbox import _FINAL_STATUSES

    candidate = _validate_payload(json.loads(_canonical(dict(candidate_payload))))
    previous = None
    if previous_payload is not None:
        previous = _validate_payload(
            json.loads(_canonical(dict(previous_payload)))
        )
        if (
            previous["namespace"] != candidate["namespace"]
            or previous["binding"] != candidate["binding"]
            or previous["key_epoch"] != candidate["key_epoch"]
            or previous["archive_cursor"] > candidate["archive_cursor"]
            or previous["retention_cursor"] > candidate["retention_cursor"]
        ):
            raise QueueUnavailable(
                "inbox archive projection predecessor identity or cursor mismatch"
            )
    if (
        not isinstance(archive_reader, GraphArchiveReader)
        or candidate["namespace"] not in ("inbox_retired_event", "inbox_retired_task")
        or not isinstance(inbox_binding, str)
        or not re.fullmatch(r"[0-9a-f]{64}", inbox_binding)
        or not hmac.compare_digest(candidate["binding"], inbox_binding)
        or type(inbox_key) is not bytes
        or len(inbox_key) < 32
        or hmac.compare_digest(inbox_key, archive_reader.source_key)
        or not isinstance(inbox_source_id, str)
        or re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", inbox_source_id) is None
        or not isinstance(inbox_owner, str)
        or not inbox_owner.strip()
        or len(inbox_owner) > 256
        or not hmac.compare_digest(
            hmac.new(
                inbox_key,
                ("heavy-inbox.v1\n" + inbox_source_id + "\n" + inbox_owner.strip().lower()).encode(),
                hashlib.sha256,
            ).hexdigest(),
            inbox_binding,
        )
        or not isinstance(delivery_destination, str)
        or re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", delivery_destination) is None
        or not hmac.compare_digest(
            delivery_mac(
                archive_reader.source_key,
                "heavy-delivery-binding.v1",
                {"source": inbox_binding, "destination": delivery_destination},
            ),
            archive_reader.source_binding,
        )
    ):
        raise QueueUnavailable("inbox archive projection identity mismatch")
    if (candidate["archive_cursor"], candidate["archive_head_sha256"]) != (
        archive_reader.cursor,
        archive_reader.head,
    ):
        raise QueueUnavailable("inbox archive projection anchor mismatch")
    if (
        type(max_keys) is not int
        or max_keys < 0
        or candidate["tombstone_count"] > max_keys
    ):
        raise QueueUnavailable("inbox archive projection key limit exceeded")
    root = Path(scratch_root)
    try:
        info = root.lstat()
    except OSError as exc:
        raise QueueUnavailable("inbox archive projection scratch unavailable") from exc
    if (
        not root.is_absolute()
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o077
    ):
        raise QueueUnavailable("inbox archive projection scratch custody invalid")

    required_boundaries = {0: "0" * 64}
    for checkpoint in (previous, candidate):
        if checkpoint is None:
            continue
        for cursor_field, head_field in (
            ("archive_cursor", "archive_head_sha256"),
            ("retention_cursor", "retention_head_sha256"),
        ):
            boundary_cursor = checkpoint[cursor_field]
            boundary_head = checkpoint[head_field]
            if (
                boundary_cursor in required_boundaries
                and required_boundaries[boundary_cursor] != boundary_head
            ):
                raise QueueUnavailable("conflicting archive boundary commitments")
            required_boundaries[boundary_cursor] = boundary_head

    event_index_key = hmac.new(
        inbox_key,
        b"heavy-inbox-retired-event-index.v1\0" + bytes.fromhex(inbox_binding),
        hashlib.sha256,
    ).digest()
    task_index_key = hmac.new(
        inbox_key,
        b"heavy-inbox-task-index.v1\0" + bytes.fromhex(inbox_binding),
        hashlib.sha256,
    ).digest()

    def retired_event_key(event_id: str) -> bytes:
        if not isinstance(event_id, str) or re.fullmatch(r"[0-9a-f]{64}", event_id) is None:
            raise QueueUnavailable("invalid archived inbox event identity")
        return hmac.new(
            event_index_key,
            b"heavy-inbox-retired-event.v1\0" + bytes.fromhex(event_id),
            hashlib.sha256,
        ).digest()

    def retired_task_key(task_ref: str) -> bytes:
        if not isinstance(task_ref, str) or re.fullmatch(r"[0-9a-f]{64}", task_ref) is None:
            raise QueueUnavailable("invalid archived inbox task identity")
        return hmac.new(
            task_index_key,
            b"heavy-inbox-task.v1\0" + bytes.fromhex(task_ref),
            hashlib.sha256,
        ).digest()

    cursor = 0
    head = "0" * 64
    seen_boundaries = {0}
    segments = 0
    count = 0
    pending_keys: list[bytes] = []

    def flush_keys(connection: sqlite3.Connection) -> None:
        if not pending_keys:
            return
        try:
            connection.executemany(
                "INSERT INTO keys VALUES(?)",
                ((key,) for key in pending_keys),
            )
        except sqlite3.IntegrityError as exc:
            raise QueueUnavailable(
                "duplicate inbox archive tombstone identity"
            ) from exc
        pending_keys.clear()

    try:
        with tempfile.TemporaryDirectory(
            prefix="assistx-inbox-archive-proof-", dir=root
        ) as work:
            conn = sqlite3.connect(Path(work) / "keys.sqlite")
            try:
                conn.execute("PRAGMA cache_size=-8192")
                conn.execute("PRAGMA temp_store=FILE")
                conn.execute("CREATE TABLE keys (key BLOB PRIMARY KEY) WITHOUT ROWID")
                conn.execute("BEGIN IMMEDIATE")
                for batches, start, through, digest in archive_reader.segments_with_evidence():
                    if start != cursor:
                        raise QueueUnavailable("inbox archive segment cursor discontinuity")
                    for batch in batches:
                        for event in batch["payload"]["events"]:
                            cursor += 1
                            if cursor > candidate["retention_cursor"]:
                                continue
                            if candidate["namespace"] == "inbox_retired_event":
                                key = retired_event_key(event["event_id"])
                            elif event["status"] in _FINAL_STATUSES:
                                key = retired_task_key(event["task_ref"])
                            else:
                                continue
                            count += 1
                            if count > max_keys or count > candidate["tombstone_count"]:
                                raise QueueUnavailable(
                                    "inbox archive projection exceeds committed key limit"
                                )
                            pending_keys.append(key)
                            if len(pending_keys) >= 4096:
                                flush_keys(conn)
                    if cursor != through:
                        raise QueueUnavailable("inbox archive segment event count mismatch")
                    flush_keys(conn)
                    head = digest
                    cursor = through
                    segments += 1
                    if cursor in required_boundaries:
                        if required_boundaries[cursor] != head:
                            raise QueueUnavailable(
                                "authenticated archive boundary digest mismatch"
                            )
                        seen_boundaries.add(cursor)

                flush_keys(conn)
                if (
                    not required_boundaries.keys() <= seen_boundaries
                    or (cursor, head)
                    != (candidate["archive_cursor"], candidate["archive_head_sha256"])
                ):
                    raise QueueUnavailable(
                        "retention or archive cursor is not a sealed archive boundary"
                    )
                if count != candidate["tombstone_count"]:
                    raise QueueUnavailable("inbox archive projection key count mismatch")
                conn.commit()

                def partition_reader(partition: int) -> Iterator[bytes]:
                    lower = bytes((partition,)) + b"\0" * 31
                    if partition < 255:
                        upper = bytes((partition + 1,)) + b"\0" * 31
                        rows = conn.execute(
                            "SELECT key FROM keys WHERE key>=? AND key<? ORDER BY key",
                            (lower, upper),
                        )
                    else:
                        rows = conn.execute(
                            "SELECT key FROM keys WHERE key>=? ORDER BY key",
                            (lower,),
                        )
                    try:
                        for row in rows:
                            yield row[0]
                    finally:
                        rows.close()

                for partition in range(256):
                    for _ in _verified_partition(partition_reader, partition, candidate):
                        pass
            finally:
                conn.close()
    except QueueUnavailable:
        raise
    except (OSError, sqlite3.Error) as exc:
        raise QueueUnavailable(
            "inbox archive projection unavailable or duplicate key"
        ) from exc

    return InboxArchiveProjectionEvidence(
        payload_sha256=hashlib.sha256(_canonical(candidate)).hexdigest(),
        archive_cursor=cursor,
        archive_head_sha256=head,
        archive_segments=segments,
        retention_cursor=candidate["retention_cursor"],
        projected_keys=count,
        namespace=candidate["namespace"],
    )


@dataclass(frozen=True)
class VerifiedInboxReplicaHandoff:
    continuity: ExactContinuityEvidence
    projection: InboxArchiveProjectionEvidence
    replica_receipt_sha256: str
    manifest_sha256: str


def verify_inbox_replica_handoff(
    previous_receipt_raw: bytes,
    candidate_payload: Mapping[str, Any],
    *,
    pinned_key: PinnedWitnessKey,
    archive_reader: GraphArchiveReader,
    inbox_binding: str,
    inbox_key: bytes,
    inbox_source_id: str,
    inbox_owner: str,
    delivery_destination: str,
    replica_root: Path,
    replica_id: str,
    scratch_root: Path,
    max_keys: int,
    max_replica_bytes: int,
) -> VerifiedInboxReplicaHandoff:
    """Verify an inbox tombstone handoff from its actual archive and replica.

    This is the inbox analogue of verify_staging_replica_handoff(). The inbox
    source identity/key is distinct from the downstream delivery/archive key.
    The archive-to-inbox binding is recomputed from the authenticated delivery
    identity, and the candidate tombstone set is independently projected from
    archived events. The signed predecessor must already name its cold
    manifest. This client-side proof does not sign, publish, or grant retention.
    """
    from .heavy_cold_tombstone import (
        ColdTombstoneSnapshot,
        _canonical as cold_canonical,
        _read_regular_file,
        _strict_json as cold_json,
        _validate_manifest,
    )
    from .heavy_cold_tombstone_replica import _load_receipt, restore_cold_replica
    from .heavy_tombstone_witness import (
        build_successor_payload,
        verify_index_audit_matches_receipt,
    )

    current = verify_signed_receipt(previous_receipt_raw, pinned_key=pinned_key)
    old = current.payload
    proposed = json.loads(_canonical(_validate_successor(current, candidate_payload)))
    if (
        proposed["namespace"] not in ("inbox_retired_event", "inbox_retired_task")
        or proposed["binding"] != inbox_binding
        or old["cold_manifest_sha256"] is None
        or proposed["cold_manifest_sha256"] is None
    ):
        raise QueueUnavailable("inbox handoff requires enrolled cold source identity")
    if (
        type(max_keys) is not int
        or max_keys < 0
        or proposed["tombstone_count"] > max_keys
        or type(max_replica_bytes) is not int
        or max_replica_bytes <= 0
    ):
        raise QueueUnavailable("inbox handoff capacity limit exceeded")
    root = Path(scratch_root)
    source = Path(replica_root)
    try:
        info = root.lstat()
    except OSError as exc:
        raise QueueUnavailable("inbox handoff scratch unavailable") from exc
    if (
        not root.is_absolute()
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o077
        or not source.is_absolute()
    ):
        raise QueueUnavailable("inbox handoff scratch or replica custody invalid")

    raw, receipt = _load_receipt(source, replica_id)
    if (
        hashlib.sha256(raw).hexdigest() != proposed["replica_receipt_sha256"]
        or receipt["manifest_sha256"] != proposed["cold_manifest_sha256"]
        or receipt["total_bytes"] > max_replica_bytes
    ):
        raise QueueUnavailable("inbox handoff replica commitment or byte limit mismatch")

    if not isinstance(archive_reader, GraphArchiveReader):
        raise QueueUnavailable("inbox handoff requires an authenticated archive reader")
    projection = verify_inbox_archive_projection(
        archive_reader,
        proposed,
        inbox_binding=inbox_binding,
        inbox_key=inbox_key,
        inbox_source_id=inbox_source_id,
        inbox_owner=inbox_owner,
        delivery_destination=delivery_destination,
        scratch_root=root,
        max_keys=max_keys,
        previous_payload=old,
    )
    try:
        with tempfile.TemporaryDirectory(
            prefix="assistx-inbox-handoff-", dir=root
        ) as work:
            restored = restore_cold_replica(
                source, replica_id, Path(work) / "restored",
                expected_manifest_sha256=proposed["cold_manifest_sha256"],
                expected_receipt_sha256=proposed["replica_receipt_sha256"],
            )
            manifest = restored.manifest
            for field in ("namespace", "binding", "key_epoch"):
                if manifest[field] != proposed[field]:
                    raise QueueUnavailable("inbox handoff manifest identity mismatch")
            if manifest["generation"] == old["cold_manifest_generation"]:
                if restored.manifest_digest_sha256 != old["cold_manifest_sha256"]:
                    raise QueueUnavailable("inbox handoff predecessor manifest mismatch")
                previous = restored
            else:
                if manifest["previous_manifest_sha256"] != old["cold_manifest_sha256"]:
                    raise QueueUnavailable("inbox handoff predecessor manifest mismatch")
                previous_raw = _read_regular_file(
                    restored.root / "manifests" / (old["cold_manifest_sha256"] + ".json"),
                    immutable=True, max_bytes=262144,
                )
                previous_manifest = _validate_manifest(cold_json(previous_raw))
                if (
                    hashlib.sha256(previous_raw).hexdigest() != old["cold_manifest_sha256"]
                    or cold_canonical(previous_manifest) != previous_raw
                    or previous_manifest["key_epoch"] != old["key_epoch"]
                ):
                    raise QueueUnavailable("inbox handoff predecessor manifest invalid")
                previous = ColdTombstoneSnapshot(
                    restored.root, previous_manifest, old["cold_manifest_sha256"]
                )

            old_audit = dict(
                previous.audit(),
                retention_cursor=old["retention_cursor"],
                retention_head_sha256=old["retention_head_sha256"],
            )
            verify_index_audit_matches_receipt(old_audit, current)
            audit = dict(
                restored.audit(),
                retention_cursor=proposed["retention_cursor"],
                retention_head_sha256=proposed["retention_head_sha256"],
            )
            rebuilt = build_successor_payload(
                current,
                namespace=proposed["namespace"],
                binding=proposed["binding"],
                key_epoch=proposed["key_epoch"],
                index_audit=audit,
                archive_cursor=projection.archive_cursor,
                archive_head_sha256=projection.archive_head_sha256,
                replica_receipt_sha256=proposed["replica_receipt_sha256"],
            )
            if _canonical(rebuilt) != _canonical(proposed):
                raise QueueUnavailable("inbox handoff restored audit differs from proposal")
            continuity = verify_exact_set_successor(
                previous_receipt_raw,
                proposed,
                pinned_key=pinned_key,
                previous_partition=previous.iter_partition,
                candidate_partition=restored.iter_partition,
            )
            if projection.payload_sha256 != continuity.candidate_payload_sha256:
                raise QueueUnavailable("inbox handoff evidence payload mismatch")
            after = archive_reader.audit()
            if (after["cursor"], after["head"]) != (
                projection.archive_cursor,
                projection.archive_head_sha256,
            ):
                raise QueueUnavailable("inbox handoff archive changed")
    except QueueUnavailable:
        raise
    except (OSError, sqlite3.Error) as exc:
        raise QueueUnavailable("inbox replica handoff unavailable") from exc

    return VerifiedInboxReplicaHandoff(
        continuity=continuity,
        projection=projection,
        replica_receipt_sha256=proposed["replica_receipt_sha256"],
        manifest_sha256=proposed["cold_manifest_sha256"],
    )


def verify_inbox_replica_handoff_from_custody(
    previous_receipt_raw: bytes,
    candidate_payload: Mapping[str, Any],
    *,
    pinned_key: PinnedWitnessKey,
    archive_reader: GraphArchiveReader,
    inbox_custody_root: Path,
    authorize_inbox: Callable[[str, str, str], bool],
    delivery_destination: str,
    replica_root: Path,
    replica_id: str,
    scratch_root: Path,
    max_keys: int,
    max_replica_bytes: int,
) -> VerifiedInboxReplicaHandoff:
    """Run the inbox handoff using a key loaded from protected custody.

    The expected inbox binding is taken from the verified signed predecessor;
    callers do not pass raw key bytes, source IDs, or owner strings. The
    custodied identity is checked against the archive transport identity and
    then passed into the same restore, continuity and projection gate.
    """
    from .heavy_archive_custody import open_custodied_inbox_identity

    current = verify_signed_receipt(previous_receipt_raw, pinned_key=pinned_key)
    identity = open_custodied_inbox_identity(
        inbox_custody_root,
        expected_binding=current.payload["binding"],
        expected_key_epoch=current.payload["key_epoch"],
        archive_reader=archive_reader,
        authorize=authorize_inbox,
    )
    return verify_inbox_replica_handoff(
        previous_receipt_raw,
        candidate_payload,
        pinned_key=pinned_key,
        archive_reader=archive_reader,
        inbox_binding=identity.binding,
        inbox_key=identity.key,
        inbox_source_id=identity.source_id,
        inbox_owner=identity.owner,
        delivery_destination=delivery_destination,
        replica_root=replica_root,
        replica_id=replica_id,
        scratch_root=scratch_root,
        max_keys=max_keys,
        max_replica_bytes=max_replica_bytes,
    )
