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

from .heavy_task_queue import QueueUnavailable
from .heavy_tombstone_witness import (
    PinnedWitnessKey,
    _canonical,
    _validate_successor,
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
