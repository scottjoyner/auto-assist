"""Exact append-only evidence verification for a witness-side CAS boundary.

A rising count and a different root alone cannot prove set inclusion. This
verifier recomputes both signed/proposed partition inventories while streaming
the old set as a subset of the new one. It does not sign, publish, authorize
retention, verify archive custody, or establish independent administration.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from .heavy_cold_tombstone_replica import VerifiedColdReplica
from .heavy_graph_restore import GraphArchiveReader
from .heavy_task_queue import QueueUnavailable
from .heavy_tombstone_witness import (
    PinnedWitnessKey,
    _canonical,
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
    if not isinstance(replica, VerifiedColdReplica):
        raise QueueUnavailable("verified cold replica result required")
    old = current.payload
    old_generation = old["cold_manifest_generation"]
    if (
        old_generation is not None
        and frozen_candidate["cold_manifest_generation"] == old_generation + 1
        and replica.previous_manifest_sha256 != old["cold_manifest_sha256"]
    ):
        raise QueueUnavailable("replica does not extend witnessed manifest")
    if (
        old_generation is None
        and replica.previous_manifest_sha256 is not None
    ):
        raise QueueUnavailable("initial replica has unexpected manifest predecessor")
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
    trusted prefix is audited before and after the key/replica handoff. The
    witness service must still independently fetch and validate this evidence;
    this client wrapper does not prove source-owner completeness or admin
    separation.
    """
    if not isinstance(archive_reader, GraphArchiveReader):
        raise QueueUnavailable("custodied graph archive reader required")
    before = archive_reader.audit()
    if (
        not isinstance(before, Mapping)
        or before.get("status") != "verified"
        or type(before.get("cursor")) is not int
        or not isinstance(before.get("head"), str)
        or before["cursor"] != archive_reader.cursor
        or before["head"] != archive_reader.head
    ):
        raise QueueUnavailable("custodied archive audit identity invalid")
    current = verify_signed_receipt(previous_receipt_raw, pinned_key=pinned_key)
    # A valid newer prefix must extend the *signed* old archive head, not
    # merely have a larger cursor and a different digest.
    old = current.payload
    try:
        for _ in archive_reader.segments(
            after=old["archive_cursor"], previous=old["archive_head_sha256"]
        ):
            pass
    except Exception as exc:
        raise QueueUnavailable("archive does not extend witnessed head") from exc

    verified = verify_and_build_replica_successor(
        previous_receipt_raw,
        candidate_payload,
        pinned_key=pinned_key,
        previous_partition=previous_partition,
        candidate_partition=candidate_partition,
        index_audit=index_audit,
        archive_cursor=before["cursor"],
        archive_head_sha256=before["head"],
        replica=replica,
    )
    after = archive_reader.audit()
    if dict(after) != dict(before):
        raise QueueUnavailable("custodied archive changed during checkpoint handoff")
    return verified
