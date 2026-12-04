"""Verify externally witnessed monotonic checkpoints for exact tombstone indexes.

This module verifies signed receipts and defines the client-facing witness
protocol. It never creates or stores witness signing keys and it cannot make a
same-administrator host an independent custodian. Service-side source admission
lives in the separate witness-source module; the durable CAS backend must remain
inside the independently administered witness process.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from typing import Any, Mapping, Protocol

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .heavy_cold_tombstone_replica import VerifiedColdReplica
from .heavy_task_queue import QueueUnavailable

_RECEIPT_SCHEMA = "heavy-tombstone-witness-receipt.v1"
_PAYLOAD_SCHEMA = "heavy-tombstone-checkpoint.v3"
_ZERO = "0" * 64
_PARTITIONS = 256
_MAX_COUNTER = (1 << 63) - 1
_HEX = re.compile(r"[0-9a-f]{64}\Z")
_NAMESPACE = re.compile(r"[a-z][a-z0-9_]{0,27}\Z")
_KEY_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")


class WitnessPreflightRejected(QueueUnavailable):
    """A witness rejected a candidate before invoking durable CAS."""


_PAYLOAD_FIELDS = frozenset(
    {
        "schema",
        "namespace",
        "binding",
        "key_epoch",
        "sequence",
        "previous_receipt_sha256",
        "partition_count",
        "tombstone_count",
        "partition_counts",
        "partition_roots_sha256",
        "content_root_sha256",
        "archive_cursor",
        "archive_head_sha256",
        "retention_cursor",
        "retention_head_sha256",
        "replica_receipt_sha256",
        "cold_manifest_generation",
        "cold_manifest_sha256",
    }
)


def _canonical(value: Any) -> bytes:
    try:
        return json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        ).encode("ascii")
    except (TypeError, ValueError, UnicodeError) as exc:
        raise QueueUnavailable("witness receipt is not canonical JSON data") from exc


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant: {value}")


def _strict_json(raw: bytes) -> Any:
    if type(raw) is not bytes or not raw or len(raw) > 131072:
        raise QueueUnavailable("witness receipt size or type invalid")
    try:
        text = raw.decode("utf-8", errors="strict")
        return json.loads(
            text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_constant,
        )
    except (UnicodeError, ValueError, TypeError, RecursionError) as exc:
        raise QueueUnavailable("witness receipt JSON invalid") from exc


def _is_digest(value: Any) -> bool:
    return isinstance(value, str) and _HEX.fullmatch(value) is not None


def _content_root_sha256(
    namespace: str,
    binding: str,
    partition_roots_sha256: Mapping[str, str],
) -> str:
    """Reproduce PartitionedExactTombstoneIndex.audit() content-root format."""
    root = hashlib.sha256()
    root.update(b"heavy-exact-tombstone-index-root.v1\0")
    root.update(namespace.encode("ascii"))
    root.update(bytes.fromhex(binding))
    root.update(_PARTITIONS.to_bytes(2, "big"))
    for partition in range(_PARTITIONS):
        key = f"{partition:02x}"
        root.update(bytes((partition,)))
        root.update(bytes.fromhex(partition_roots_sha256[key]))
    return root.hexdigest()


def _validate_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict) or set(payload) != _PAYLOAD_FIELDS:
        raise QueueUnavailable("tombstone checkpoint payload schema mismatch")
    if (
        payload["schema"] != _PAYLOAD_SCHEMA
        or not isinstance(payload["namespace"], str)
        or _NAMESPACE.fullmatch(payload["namespace"]) is None
        or not _is_digest(payload["binding"])
        or not _is_digest(payload["key_epoch"])
        or type(payload["sequence"]) is not int
        or payload["sequence"] < 0
        or payload["sequence"] > _MAX_COUNTER
        or type(payload["partition_count"]) is not int
        or payload["partition_count"] != _PARTITIONS
        or type(payload["tombstone_count"]) is not int
        or payload["tombstone_count"] < 0
        or payload["tombstone_count"] > _MAX_COUNTER
        or type(payload["archive_cursor"]) is not int
        or payload["archive_cursor"] < 0
        or payload["archive_cursor"] > _MAX_COUNTER
        or not _is_digest(payload["archive_head_sha256"])
        or type(payload["retention_cursor"]) is not int
        or not 0 <= payload["retention_cursor"] <= payload["archive_cursor"]
        or not _is_digest(payload["retention_head_sha256"])
        or ((payload["retention_cursor"] == 0) != (payload["retention_head_sha256"] == _ZERO))
        or not _is_digest(payload["replica_receipt_sha256"])
        or not _is_digest(payload["content_root_sha256"])
    ):
        raise QueueUnavailable("tombstone checkpoint payload fields invalid")

    manifest_generation = payload["cold_manifest_generation"]
    manifest_digest = payload["cold_manifest_sha256"]
    if (
        (manifest_generation is None) != (manifest_digest is None)
        or (
            manifest_generation is not None
            and (
                type(manifest_generation) is not int
                or not 0 <= manifest_generation <= _MAX_COUNTER
                or not _is_digest(manifest_digest)
            )
        )
    ):
        raise QueueUnavailable("cold manifest checkpoint identity invalid")

    previous = payload["previous_receipt_sha256"]
    if payload["sequence"] == 0:
        if previous is not None:
            raise QueueUnavailable("genesis checkpoint cannot name a predecessor")
    elif not _is_digest(previous):
        raise QueueUnavailable("checkpoint predecessor digest invalid")

    counts = payload["partition_counts"]
    roots = payload["partition_roots_sha256"]
    if (
        not isinstance(counts, dict)
        or set(counts) != {f"{partition:02x}" for partition in range(_PARTITIONS)}
        or any(
            type(value) is not int or value < 0 or value > _MAX_COUNTER
            for value in counts.values()
        )
        or sum(counts.values()) != payload["tombstone_count"]
        or not isinstance(roots, dict)
        or set(roots) != {f"{partition:02x}" for partition in range(_PARTITIONS)}
        or any(not _is_digest(value) for value in roots.values())
    ):
        raise QueueUnavailable("tombstone checkpoint partition inventory invalid")

    expected_root = _content_root_sha256(
        payload["namespace"], payload["binding"], roots
    )
    if not hmac.compare_digest(expected_root, payload["content_root_sha256"]):
        raise QueueUnavailable("tombstone checkpoint content root mismatch")
    return payload


@dataclass(frozen=True)
class PinnedWitnessKey:
    """Externally pinned Ed25519 public key; private key stays off-process."""

    key_id: str
    public_key_bytes: bytes
    fingerprint_sha256: str

    def __post_init__(self) -> None:
        if (
            not isinstance(self.key_id, str)
            or _KEY_ID.fullmatch(self.key_id) is None
            or type(self.public_key_bytes) is not bytes
            or len(self.public_key_bytes) != 32
            or not _is_digest(self.fingerprint_sha256)
            or not hmac.compare_digest(
                hashlib.sha256(self.public_key_bytes).hexdigest(),
                self.fingerprint_sha256,
            )
        ):
            raise ValueError("invalid externally pinned witness key")
        try:
            Ed25519PublicKey.from_public_bytes(self.public_key_bytes)
        except ValueError as exc:
            raise ValueError("invalid Ed25519 witness public key") from exc


@dataclass(frozen=True)
class VerifiedWitnessReceipt:
    """Immutable verified envelope; payload is decoded afresh on access."""

    raw: bytes
    digest_sha256: str
    key_id: str
    _payload_json: bytes

    @property
    def payload(self) -> dict[str, Any]:
        value = _strict_json(self._payload_json)
        if not isinstance(value, dict):
            raise QueueUnavailable("verified checkpoint payload corrupted in memory")
        return value


class MonotonicCheckpointWitness(Protocol):
    """External service contract; CAS persistence must be atomic and durable."""

    def read_latest(self) -> bytes | None:
        """Return the latest signed receipt, or None if not initialized."""

    def compare_and_swap(
        self,
        *,
        expected_sequence: int,
        expected_receipt_sha256: str,
        payload: Mapping[str, Any],
    ) -> bytes:
        """Atomically persist and return the witness-signed successor receipt.

        A production implementation must independently fetch the replica using
        witness-owned credentials; verify the receipt digest, every object,
        manifest ancestry and partition root; run exact-set continuity against
        its own prior witnessed partition streams; independently run
        archive-to-tombstone source-completeness checks for every replay
        namespace; compare source-derived keys with witness-owned partitioned
        indexes; and validate source-owner archive evidence before durable CAS
        and signing. Client-supplied counts, digests or completeness reports are
        not evidence by themselves.
        """


def verify_signed_receipt(
    raw: bytes,
    *,
    pinned_key: PinnedWitnessKey,
) -> VerifiedWitnessReceipt:
    """Verify canonical encoding, exact schema, signer pin and Ed25519 signature."""
    envelope = _strict_json(raw)
    if (
        not isinstance(envelope, dict)
        or set(envelope) != {"schema", "key_id", "payload", "signature"}
        or envelope["schema"] != _RECEIPT_SCHEMA
        or envelope["key_id"] != pinned_key.key_id
        or not isinstance(envelope["signature"], str)
    ):
        raise QueueUnavailable("witness receipt envelope mismatch")
    payload = _validate_payload(envelope["payload"])
    if _canonical(envelope) != raw:
        raise QueueUnavailable("witness receipt encoding is not canonical")
    try:
        signature = base64.b64decode(envelope["signature"], validate=True)
        canonical_signature = base64.b64encode(signature).decode("ascii")
        if len(signature) != 64 or canonical_signature != envelope["signature"]:
            raise ValueError("signature encoding")
        unsigned = {
            "schema": _RECEIPT_SCHEMA,
            "key_id": pinned_key.key_id,
            "payload": payload,
        }
        Ed25519PublicKey.from_public_bytes(pinned_key.public_key_bytes).verify(
            signature, _canonical(unsigned)
        )
    except (ValueError, InvalidSignature) as exc:
        raise QueueUnavailable("witness receipt signature invalid") from exc
    payload_json = _canonical(payload)
    return VerifiedWitnessReceipt(
        raw=raw,
        digest_sha256=hashlib.sha256(raw).hexdigest(),
        key_id=pinned_key.key_id,
        _payload_json=payload_json,
    )


def _validate_successor(
    current: VerifiedWitnessReceipt,
    candidate_payload: Mapping[str, Any],
) -> dict[str, Any]:
    candidate = _validate_payload(dict(candidate_payload))
    previous = current.payload
    if (
        candidate["namespace"] != previous["namespace"]
        or candidate["binding"] != previous["binding"]
        or candidate["key_epoch"] != previous["key_epoch"]
        or candidate["sequence"] != previous["sequence"] + 1
        or candidate["previous_receipt_sha256"] != current.digest_sha256
        or candidate["archive_cursor"] < previous["archive_cursor"]
        or candidate["tombstone_count"] < previous["tombstone_count"]
    ):
        raise QueueUnavailable("checkpoint is not a monotonic successor")

    if candidate["archive_cursor"] == previous["archive_cursor"] and (
        candidate["archive_head_sha256"] != previous["archive_head_sha256"]
    ):
        raise QueueUnavailable("archive head changed without cursor advancement")
    if candidate["archive_cursor"] > previous["archive_cursor"] and (
        candidate["archive_head_sha256"] == previous["archive_head_sha256"]
        or candidate["replica_receipt_sha256"] == previous["replica_receipt_sha256"]
    ):
        raise QueueUnavailable(
            "archive advancement lacks a new head or replica receipt"
        )

    if candidate["retention_cursor"] < previous["retention_cursor"]:
        raise QueueUnavailable("retention cursor regressed")
    if candidate["retention_cursor"] == previous["retention_cursor"] and (
        candidate["retention_head_sha256"] != previous["retention_head_sha256"]
    ):
        raise QueueUnavailable("retention head changed without cursor advancement")
    if candidate["retention_cursor"] > previous["retention_cursor"] and (
        candidate["retention_head_sha256"] == previous["retention_head_sha256"]
    ):
        raise QueueUnavailable("retention cursor advanced without boundary change")

    old_counts = previous["partition_counts"]
    new_counts = candidate["partition_counts"]
    old_roots = previous["partition_roots_sha256"]
    new_roots = candidate["partition_roots_sha256"]
    for partition in range(_PARTITIONS):
        key = f"{partition:02x}"
        if new_counts[key] < old_counts[key]:
            raise QueueUnavailable("append-only tombstone partition count regressed")
        if new_counts[key] == old_counts[key] and new_roots[key] != old_roots[key]:
            raise QueueUnavailable(
                "partition content changed without count advancement"
            )
        if new_counts[key] > old_counts[key] and new_roots[key] == old_roots[key]:
            raise QueueUnavailable("partition count advanced without content change")
    if candidate["tombstone_count"] == previous["tombstone_count"] and (
        candidate["content_root_sha256"] != previous["content_root_sha256"]
    ):
        raise QueueUnavailable("tombstone set changed without cardinality advancement")
    if candidate["tombstone_count"] > previous["tombstone_count"] and (
        candidate["content_root_sha256"] == previous["content_root_sha256"]
    ):
        raise QueueUnavailable("tombstone cardinality advanced without content change")

    old_generation = previous["cold_manifest_generation"]
    new_generation = candidate["cold_manifest_generation"]
    old_manifest = previous["cold_manifest_sha256"]
    new_manifest = candidate["cold_manifest_sha256"]
    if old_generation is None:
        if new_generation not in (None, 0):
            raise QueueUnavailable("cold manifest generation must start at zero")
    elif (
        new_generation is None
        or new_generation not in (old_generation, old_generation + 1)
        or (new_generation == old_generation and new_manifest != old_manifest)
        or (new_generation == old_generation + 1 and new_manifest == old_manifest)
    ):
        raise QueueUnavailable("cold manifest generation or digest regressed")
    return candidate


def build_successor_payload(
    current: VerifiedWitnessReceipt,
    *,
    namespace: str,
    binding: str,
    key_epoch: str,
    index_audit: Mapping[str, Any],
    archive_cursor: int,
    archive_head_sha256: str,
    replica_receipt_sha256: str,
) -> dict[str, Any]:
    """Bind an exact index audit and caller-supplied evidence digests to next head.

    The external witness service, not this client-side builder, must fetch and
    independently validate the archive and replica evidence before signing.
    """
    previous = current.payload
    if (
        namespace != previous["namespace"]
        or binding != previous["binding"]
        or key_epoch != previous["key_epoch"]
    ):
        raise QueueUnavailable("checkpoint identity or key epoch changed")
    if (
        not isinstance(index_audit, Mapping)
        or index_audit.get("status") != "verified"
        or index_audit.get("exact") is not True
        or index_audit.get("false_positive_possible") is not False
        or type(index_audit.get("partition_count")) is not int
        or index_audit.get("partition_count") != _PARTITIONS
        or index_audit.get("root_authentic") is not False
        or index_audit.get("external_monotonic_anchor") is not False
        or index_audit.get("namespace") != namespace
        or index_audit.get("binding") != binding
    ):
        raise QueueUnavailable("exact partitioned index audit required")

    raw_counts = index_audit.get("partition_rows")
    roots = index_audit.get("partition_roots_sha256")
    if not isinstance(raw_counts, Mapping) or not isinstance(roots, Mapping):
        raise QueueUnavailable("partition audit inventory missing")
    counts = {f"{partition:02x}": 0 for partition in range(_PARTITIONS)}
    for partition, count in raw_counts.items():
        if type(partition) is not int or not 0 <= partition < _PARTITIONS:
            raise QueueUnavailable("partition audit contains invalid partition")
        counts[f"{partition:02x}"] = count
    if (
        type(index_audit.get("rows")) is not int
        or index_audit["rows"] < 0
        or index_audit["rows"] > _MAX_COUNTER
    ):
        raise QueueUnavailable("partition audit row count invalid")
    retention_cursor = index_audit.get("retention_cursor")
    retention_head_sha256 = index_audit.get("retention_head_sha256")
    if (
        type(retention_cursor) is not int
        or not 0 <= retention_cursor <= archive_cursor
        or not _is_digest(retention_head_sha256)
        or ((retention_cursor == 0) != (retention_head_sha256 == _ZERO))
    ):
        raise QueueUnavailable("exact retention boundary audit required")
    cold_manifest_digest = index_audit.get("manifest_sha256")
    cold_manifest_generation = index_audit.get("manifest_generation")
    if (
        (cold_manifest_digest is None) != (cold_manifest_generation is None)
        or (
            cold_manifest_digest is not None
            and (
                not _is_digest(cold_manifest_digest)
                or type(cold_manifest_generation) is not int
                or not 0 <= cold_manifest_generation <= _MAX_COUNTER
            )
        )
    ):
        raise QueueUnavailable("cold manifest audit identity invalid")
    payload = {
        "schema": _PAYLOAD_SCHEMA,
        "namespace": namespace,
        "binding": binding,
        "key_epoch": key_epoch,
        "sequence": previous["sequence"] + 1,
        "previous_receipt_sha256": current.digest_sha256,
        "partition_count": _PARTITIONS,
        "tombstone_count": index_audit.get("rows"),
        "partition_counts": counts,
        "partition_roots_sha256": dict(roots),
        "content_root_sha256": index_audit.get("content_root_sha256"),
        "archive_cursor": archive_cursor,
        "archive_head_sha256": archive_head_sha256,
        "retention_cursor": retention_cursor,
        "retention_head_sha256": retention_head_sha256,
        "replica_receipt_sha256": replica_receipt_sha256,
        "cold_manifest_generation": cold_manifest_generation,
        "cold_manifest_sha256": cold_manifest_digest,
    }
    return _validate_payload(payload)



def build_successor_payload_from_verified_replica(
    current: VerifiedWitnessReceipt,
    *,
    namespace: str,
    binding: str,
    key_epoch: str,
    index_audit: Mapping[str, Any],
    archive_cursor: int,
    archive_head_sha256: str,
    replica: VerifiedColdReplica,
) -> dict[str, Any]:
    """Bind a locally verified replica to the exact cold manifest audit.

    This prevents accidental manifest/receipt mix-ups in the client. It does
    not attest that the witness has independently fetched the replica; the
    witness-side CAS implementation must perform that independent validation.
    """
    if not isinstance(replica, VerifiedColdReplica):
        raise QueueUnavailable("verified cold replica result required")
    if (
        not _is_digest(replica.receipt_sha256)
        or not _is_digest(replica.manifest_sha256)
        or type(replica.manifest_generation) is not int
        or not 0 <= replica.manifest_generation <= _MAX_COUNTER
        or not _is_digest(replica.content_root_sha256)
        or type(replica.object_count) is not int
        or replica.object_count < 1
        or type(replica.total_bytes) is not int
        or replica.total_bytes < 0
    ):
        raise QueueUnavailable("verified cold replica metadata invalid")
    if (
        not isinstance(index_audit, Mapping)
        or index_audit.get("manifest_sha256") != replica.manifest_sha256
        or index_audit.get("manifest_generation") != replica.manifest_generation
        or index_audit.get("content_root_sha256") != replica.content_root_sha256
    ):
        raise QueueUnavailable("verified replica differs from cold manifest audit")
    previous = current.payload
    generation = replica.manifest_generation
    parent = replica.previous_manifest_sha256
    if (generation == 0 and parent is not None) or (
        generation > 0 and not _is_digest(parent)
    ):
        raise QueueUnavailable("verified replica manifest parent invalid")
    old_generation = previous["cold_manifest_generation"]
    if (
        old_generation is not None
        and generation == old_generation + 1
        and parent != previous["cold_manifest_sha256"]
    ):
        raise QueueUnavailable("replica does not extend witnessed manifest")
    return build_successor_payload(
        current,
        namespace=namespace,
        binding=binding,
        key_epoch=key_epoch,
        index_audit=index_audit,
        archive_cursor=archive_cursor,
        archive_head_sha256=archive_head_sha256,
        replica_receipt_sha256=replica.receipt_sha256,
    )

def verify_index_audit_matches_receipt(
    index_audit: Mapping[str, Any],
    receipt: VerifiedWitnessReceipt,
) -> None:
    """Reject a local exact index or cold manifest that differs from its receipt."""
    payload = receipt.payload
    if (
        not isinstance(index_audit, Mapping)
        or index_audit.get("status") != "verified"
        or index_audit.get("exact") is not True
        or index_audit.get("false_positive_possible") is not False
        or index_audit.get("root_authentic") is not False
        or index_audit.get("external_monotonic_anchor") is not False
        or index_audit.get("namespace") != payload["namespace"]
        or index_audit.get("binding") != payload["binding"]
        or index_audit.get("partition_count") != _PARTITIONS
    ):
        raise QueueUnavailable("local index audit identity or exactness mismatch")
    raw_counts = index_audit.get("partition_rows")
    roots = index_audit.get("partition_roots_sha256")
    if not isinstance(raw_counts, Mapping) or not isinstance(roots, Mapping):
        raise QueueUnavailable("local index audit inventory missing")
    counts = {f"{partition:02x}": 0 for partition in range(_PARTITIONS)}
    for partition, count in raw_counts.items():
        if (
            type(partition) is not int
            or not 0 <= partition < _PARTITIONS
            or type(count) is not int
            or not 0 <= count <= _MAX_COUNTER
        ):
            raise QueueUnavailable("local index audit partition invalid")
        counts[f"{partition:02x}"] = count
    manifest_digest = index_audit.get("manifest_sha256")
    manifest_generation = index_audit.get("manifest_generation")
    if (
        type(index_audit.get("rows")) is not int
        or not 0 <= index_audit["rows"] <= _MAX_COUNTER
        or type(manifest_generation) not in (int, type(None))
        or (
            manifest_generation is not None
            and not 0 <= manifest_generation <= _MAX_COUNTER
        )
        or index_audit["rows"] != payload["tombstone_count"]
        or counts != payload["partition_counts"]
        or dict(roots) != payload["partition_roots_sha256"]
        or index_audit.get("content_root_sha256") != payload["content_root_sha256"]
        or index_audit.get("retention_cursor") != payload["retention_cursor"]
        or index_audit.get("retention_head_sha256") != payload["retention_head_sha256"]
        or manifest_digest != payload["cold_manifest_sha256"]
        or manifest_generation != payload["cold_manifest_generation"]
    ):
        raise QueueUnavailable(
            "local index or cold manifest differs from witnessed checkpoint"
        )


def publish_successor(
    witness: MonotonicCheckpointWitness,
    candidate_payload: Mapping[str, Any],
    *,
    pinned_key: PinnedWitnessKey,
) -> VerifiedWitnessReceipt:
    """Publish one successor using witness CAS; never retries an ambiguous write."""
    try:
        latest_raw = witness.read_latest()
    except Exception as exc:
        raise QueueUnavailable("external checkpoint witness unavailable") from exc
    if latest_raw is None:
        raise QueueUnavailable("external witness genesis must be enrolled out of band")
    current = verify_signed_receipt(latest_raw, pinned_key=pinned_key)
    candidate = _validate_successor(current, candidate_payload)
    candidate_bytes = _canonical(candidate)
    try:
        committed_raw = witness.compare_and_swap(
            expected_sequence=current.payload["sequence"],
            expected_receipt_sha256=current.digest_sha256,
            payload=_strict_json(candidate_bytes),
        )
    except WitnessPreflightRejected:
        raise
    except Exception as exc:
        raise QueueUnavailable(
            "witness CAS outcome unknown; read the latest head before retrying"
        ) from exc

    committed = verify_signed_receipt(committed_raw, pinned_key=pinned_key)
    _validate_successor(current, committed.payload)
    if _canonical(committed.payload) != candidate_bytes:
        raise QueueUnavailable("witness committed a different checkpoint payload")
    return committed


def verify_local_checkpoint_is_latest(
    local_receipt_raw: bytes,
    witness: MonotonicCheckpointWitness,
    *,
    pinned_key: PinnedWitnessKey,
    index_audit: Mapping[str, Any] | None = None,
) -> VerifiedWitnessReceipt:
    """Reject a valid but stale local receipt against the live witness head."""
    try:
        latest_raw = witness.read_latest()
    except Exception as exc:
        raise QueueUnavailable("external checkpoint witness unavailable") from exc
    if latest_raw is None:
        raise QueueUnavailable("external witness has no enrolled checkpoint")
    local = verify_signed_receipt(local_receipt_raw, pinned_key=pinned_key)
    latest = verify_signed_receipt(latest_raw, pinned_key=pinned_key)
    if not hmac.compare_digest(local.digest_sha256, latest.digest_sha256):
        raise QueueUnavailable(
            "local checkpoint is stale relative to witness high-water"
        )
    if (
        local.payload["cold_manifest_generation"] is not None
        and index_audit is None
    ):
        raise QueueUnavailable("local cold manifest audit required")
    if index_audit is not None:
        verify_index_audit_matches_receipt(index_audit, local)
    return local