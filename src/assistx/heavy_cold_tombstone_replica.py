"""Untrusted NAS replication and witness-anchored cold snapshot restoration.

The NAS is treated as a byte store, not as an authoritative POSIX filesystem.
Publication uses a unique replica-attempt directory, temporary files, fsync,
atomic replacement, and mandatory read-back hashing. It does not depend on
hard links, flock, chmod semantics, or cross-host exclusion.

The receipt is unsigned evidence. A separately administered witness must
independently fetch and validate it before signing its digest. Restore requires
the expected current manifest digest from that external authority.
"""

from __future__ import annotations

import ctypes
import errno
import hashlib
import os
import re
import secrets
import shutil
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from .heavy_cold_tombstone import (
    ColdTombstoneSnapshot,
    _KEY_BYTES,
    _NAMESPACE,
    _PARTITIONS,
    _canonical,
    _is_digest,
    _strict_json,
    _validate_manifest,
)
from .heavy_task_queue import QueueUnavailable

_RECEIPT_SCHEMA = "heavy-cold-tombstone-replica.v1"
_REPLICA_ID = re.compile(r"[0-9a-f]{32}\Z")
_MAX_RECEIPT_BYTES = 64 * 1024 * 1024
_MAX_OBJECTS = 100_000
_MAX_MANIFESTS = 10_000
_COPY_CHUNK_BYTES = 1024 * 1024


@dataclass(frozen=True)
class VerifiedColdReplica:
    replica_id: str
    receipt_sha256: str
    manifest_sha256: str
    manifest_generation: int
    content_root_sha256: str
    object_count: int
    total_bytes: int
    freshness_anchored: bool
    previous_manifest_sha256: str | None = None


def _plain_directory(path: Path, *, create: bool = False) -> None:
    created = False
    try:
        info = path.lstat()
    except FileNotFoundError:
        if not create:
            raise QueueUnavailable("replica directory is missing")
        try:
            path.mkdir(mode=0o755)
            created = True
        except FileExistsError:
            pass
        except OSError as exc:
            raise QueueUnavailable("replica directory cannot be created") from exc
        try:
            info = path.lstat()
        except OSError as exc:
            raise QueueUnavailable("replica directory cannot be inspected") from exc
    except OSError as exc:
        raise QueueUnavailable("replica directory cannot be inspected") from exc
    if not stat.S_ISDIR(info.st_mode):
        raise QueueUnavailable("replica path is not a real directory")
    if created:
        _fsync_directory(path.parent)


def _open_regular(path: Path, *, max_bytes: int | None = None) -> int:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise QueueUnavailable("replica object cannot be opened safely") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise QueueUnavailable("replica object is not a regular file")
        if max_bytes is not None and info.st_size > max_bytes:
            raise QueueUnavailable("replica object exceeds size limit")
        return fd
    except Exception:
        os.close(fd)
        raise


def _read_bytes(path: Path, *, max_bytes: int) -> bytes:
    fd = _open_regular(path, max_bytes=max_bytes)
    try:
        with os.fdopen(os.dup(fd), "rb") as stream:
            raw = stream.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise QueueUnavailable("replica object exceeds size limit")
        return raw
    finally:
        os.close(fd)


def _hash_path(path: Path, *, expected_bytes: int) -> str:
    fd = _open_regular(path)
    digest = hashlib.sha256()
    size = 0
    try:
        info = os.fstat(fd)
        if info.st_size != expected_bytes:
            raise QueueUnavailable("replica object length mismatch")
        with os.fdopen(os.dup(fd), "rb") as stream:
            while chunk := stream.read(_COPY_CHUNK_BYTES):
                digest.update(chunk)
                size += len(chunk)
    finally:
        os.close(fd)
    if size != expected_bytes:
        raise QueueUnavailable("replica object changed while being read")
    return digest.hexdigest()


def _fsync_directory(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError as exc:
        raise QueueUnavailable("replica directory cannot be opened for fsync") from exc
    try:
        os.fsync(fd)
    except OSError as exc:
        raise QueueUnavailable("replica directory fsync failed") from exc
    finally:
        os.close(fd)


def _rename_noreplace(source: Path, destination: Path) -> None:
    """Atomically publish a local restore directory without replacing any path."""
    try:
        renameat2 = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError as exc:
        raise QueueUnavailable(
            "atomic no-replace restore publication is unavailable"
        ) from exc
    renameat2.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    renameat2.restype = ctypes.c_int
    result = renameat2(
        -100, os.fsencode(source), -100, os.fsencode(destination), 1
    )
    if result == 0:
        return
    error_number = ctypes.get_errno()
    if error_number == errno.EEXIST:
        raise QueueUnavailable("restore destination already exists")
    cause = OSError(error_number, os.strerror(error_number), str(destination))
    raise QueueUnavailable(
        "atomic no-replace restore publication failed"
    ) from cause


def _copy_atomic(
    source: Path,
    destination: Path,
    *,
    expected_sha256: str,
    expected_bytes: int,
    mode: int | None = None,
    sync_directory: bool = True,
) -> None:
    """Copy one object, atomically install it, then hash the installed bytes."""
    source_fd = _open_regular(source)
    temporary_fd = -1
    temporary_path: Path | None = None
    digest = hashlib.sha256()
    copied = 0
    try:
        source_info = os.fstat(source_fd)
        if source_info.st_size != expected_bytes:
            raise QueueUnavailable("source object length differs from its manifest")
        temporary_fd, temporary_name = tempfile.mkstemp(
            prefix=".replica-tmp-", dir=destination.parent
        )
        temporary_path = Path(temporary_name)
        with os.fdopen(os.dup(source_fd), "rb") as input_stream:
            with os.fdopen(temporary_fd, "wb") as output_stream:
                temporary_fd = -1
                while chunk := input_stream.read(_COPY_CHUNK_BYTES):
                    output_stream.write(chunk)
                    digest.update(chunk)
                    copied += len(chunk)
                output_stream.flush()
                if mode is not None:
                    os.fchmod(output_stream.fileno(), mode)
                os.fsync(output_stream.fileno())
        if copied != expected_bytes or digest.hexdigest() != expected_sha256:
            raise QueueUnavailable("source object digest or length mismatch")
        if destination.exists() or destination.is_symlink():
            raise QueueUnavailable("replica object destination already exists")
        os.replace(temporary_path, destination)
        temporary_path = None
        if sync_directory:
            _fsync_directory(destination.parent)
        if _hash_path(destination, expected_bytes=expected_bytes) != expected_sha256:
            raise QueueUnavailable("replica read-back digest mismatch")
    except QueueUnavailable:
        raise
    except OSError as exc:
        raise QueueUnavailable("replica object publication failed") from exc
    finally:
        if temporary_fd >= 0:
            os.close(temporary_fd)
        os.close(source_fd)
        if temporary_path is not None:
            try:
                temporary_path.unlink()
            except FileNotFoundError:
                pass


def _write_atomic(
    destination: Path, content: bytes, *, mode: int | None = None
) -> None:
    fd = -1
    temporary_path: Path | None = None
    try:
        fd, name = tempfile.mkstemp(prefix=".replica-tmp-", dir=destination.parent)
        temporary_path = Path(name)
        with os.fdopen(fd, "wb") as stream:
            fd = -1
            stream.write(content)
            stream.flush()
            if mode is not None:
                os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        if destination.exists() or destination.is_symlink():
            raise QueueUnavailable("replica receipt destination already exists")
        os.replace(temporary_path, destination)
        temporary_path = None
        _fsync_directory(destination.parent)
        if _read_bytes(destination, max_bytes=len(content) + 1) != content:
            raise QueueUnavailable("replica receipt read-back mismatch")
    except QueueUnavailable:
        raise
    except OSError as exc:
        raise QueueUnavailable("replica receipt publication failed") from exc
    finally:
        if fd >= 0:
            os.close(fd)
        if temporary_path is not None:
            try:
                temporary_path.unlink()
            except FileNotFoundError:
                pass


def _segment_path(root: Path, digest: str) -> Path:
    return root / "segments" / f"{digest}.keys"


def _manifest_path(root: Path, digest: str) -> Path:
    return root / "manifests" / f"{digest}.json"


def _object_path(replica_dir: Path, kind: str, digest: str) -> Path:
    return replica_dir / "objects" / f"{kind}-{digest}.blob"


def _verify_segment(
    path: Path,
    *,
    digest: str,
    partition: int,
    descriptor: Mapping[str, Any],
    manifest: Mapping[str, Any],
) -> str:
    fd = _open_regular(path)
    content_digest = hashlib.sha256()
    partition_digest = hashlib.sha256()
    partition_digest.update(b"heavy-exact-tombstone-partition.v1\0")
    partition_digest.update(manifest["namespace"].encode("ascii"))
    partition_digest.update(bytes.fromhex(manifest["binding"]))
    partition_digest.update(bytes((partition,)))
    count = 0
    first = None
    last = None
    previous = None
    try:
        info = os.fstat(fd)
        if info.st_size != descriptor["bytes"]:
            raise QueueUnavailable("replica segment length mismatch")
        pending = b""
        with os.fdopen(os.dup(fd), "rb") as stream:
            while chunk := stream.read(_COPY_CHUNK_BYTES):
                data = pending + chunk
                complete_bytes = len(data) - (len(data) % _KEY_BYTES)
                for offset in range(0, complete_bytes, _KEY_BYTES):
                    key = data[offset : offset + _KEY_BYTES]
                    if key[0] != partition or (previous is not None and key <= previous):
                        raise QueueUnavailable(
                            "replica segment ordering or key shape invalid"
                        )
                    content_digest.update(key)
                    partition_digest.update(key)
                    previous = key
                    first = key if first is None else first
                    last = key
                    count += 1
                    if count > descriptor["count"]:
                        raise QueueUnavailable("replica segment exceeds committed count")
                pending = data[complete_bytes:]
        if pending:
            raise QueueUnavailable("replica segment ended mid-key")
    finally:
        os.close(fd)
    partition_key = f"{partition:02x}"
    actual_partition_root = partition_digest.hexdigest()
    if (
        count != descriptor["count"]
        or count * _KEY_BYTES != descriptor["bytes"]
        or content_digest.hexdigest() != digest
        or actual_partition_root != manifest["partition_roots_sha256"][partition_key]
        or first is None
        or last is None
        or first.hex() != descriptor["min_key_hex"]
        or last.hex() != descriptor["max_key_hex"]
    ):
        raise QueueUnavailable("replica segment content does not match its manifest")
    return actual_partition_root


def _source_inventory(
    source_root: Path, snapshot: ColdTombstoneSnapshot
) -> list[dict[str, Any]]:
    """Stream the complete manifest ancestry and referenced segment inventory."""
    current = snapshot.manifest
    digest = snapshot.manifest_digest_sha256
    expected_generation = current["generation"]
    objects: dict[tuple[str, str], dict[str, Any]] = {}
    verified_segments: dict[str, tuple[int, dict[str, Any], str]] = {}
    manifest_count = 0

    while True:
        raw = _read_bytes(_manifest_path(source_root, digest), max_bytes=262144)
        if hashlib.sha256(raw).hexdigest() != digest:
            raise QueueUnavailable("source manifest content address mismatch")
        parsed = _strict_json(raw)
        if _canonical(parsed) != raw:
            raise QueueUnavailable("source manifest is not canonical")
        manifest = _validate_manifest(parsed)
        if (
            manifest["namespace"] != current["namespace"]
            or manifest["binding"] != current["binding"]
            or manifest["key_epoch"] != current["key_epoch"]
            or manifest["generation"] != expected_generation
        ):
            raise QueueUnavailable("source manifest ancestry identity mismatch")

        objects[("manifest", digest)] = {
            "kind": "manifest",
            "sha256": digest,
            "bytes": len(raw),
            "partition": None,
        }
        manifest_count += 1
        if manifest_count > _MAX_MANIFESTS:
            raise QueueUnavailable("source manifest ancestry exceeds limit")

        for partition_key, descriptor in manifest["segments"].items():
            partition = int(partition_key, 16)
            segment_digest = descriptor["sha256"]
            segment_path = _segment_path(source_root, segment_digest)
            record = {
                "kind": "segment",
                "sha256": segment_digest,
                "bytes": descriptor["bytes"],
                "partition": partition,
            }
            key = ("segment", segment_digest)
            previous_record = objects.get(key)
            if previous_record is not None and previous_record != record:
                raise QueueUnavailable("source segment digest has conflicting descriptors")
            prior_segment = verified_segments.get(segment_digest)
            identity = (partition, dict(descriptor))
            expected_root = manifest["partition_roots_sha256"][partition_key]
            if prior_segment is not None:
                if prior_segment[:2] != identity or prior_segment[2] != expected_root:
                    raise QueueUnavailable("source segment is referenced inconsistently")
            else:
                actual_root = _verify_segment(
                    segment_path,
                    digest=segment_digest,
                    partition=partition,
                    descriptor=descriptor,
                    manifest=manifest,
                )
                verified_segments[segment_digest] = (*identity, actual_root)
            objects[key] = record

        if len(objects) > _MAX_OBJECTS:
            raise QueueUnavailable("source snapshot ancestry exceeds replica object limit")
        if expected_generation == 0:
            if manifest["previous_manifest_sha256"] is not None:
                raise QueueUnavailable("source genesis manifest has a predecessor")
            break
        previous = manifest["previous_manifest_sha256"]
        if not _is_digest(previous):
            raise QueueUnavailable("source manifest ancestry is incomplete")
        digest = previous
        expected_generation -= 1

    return sorted(objects.values(), key=lambda item: (item["kind"], item["sha256"]))

def _validate_receipt(payload: Any, replica_id: str) -> dict[str, Any]:
    fields = {
        "schema",
        "replica_id",
        "namespace",
        "binding",
        "key_epoch",
        "manifest_sha256",
        "manifest_generation",
        "content_root_sha256",
        "objects",
        "object_count",
        "total_bytes",
    }
    if not isinstance(payload, dict) or set(payload) != fields:
        raise QueueUnavailable("replica receipt schema mismatch")
    if (
        payload["schema"] != _RECEIPT_SCHEMA
        or payload["replica_id"] != replica_id
        or _REPLICA_ID.fullmatch(replica_id) is None
        or not isinstance(payload["namespace"], str)
        or _NAMESPACE.fullmatch(payload["namespace"]) is None
        or not _is_digest(payload["binding"])
        or not _is_digest(payload["key_epoch"])
        or not _is_digest(payload["manifest_sha256"])
        or not _is_digest(payload["content_root_sha256"])
        or type(payload["manifest_generation"]) is not int
        or payload["manifest_generation"] < 0
        or type(payload["object_count"]) is not int
        or type(payload["total_bytes"]) is not int
        or payload["total_bytes"] < 0
        or not isinstance(payload["objects"], list)
        or len(payload["objects"]) != payload["object_count"]
        or len(payload["objects"]) > _MAX_OBJECTS
    ):
        raise QueueUnavailable("replica receipt fields invalid")

    seen: set[tuple[str, str]] = set()
    order: list[tuple[str, str]] = []
    total = 0
    for item in payload["objects"]:
        if not isinstance(item, dict) or set(item) != {
            "kind",
            "sha256",
            "bytes",
            "partition",
        }:
            raise QueueUnavailable("replica object descriptor schema mismatch")
        kind = item["kind"]
        digest = item["sha256"]
        size = item["bytes"]
        partition = item["partition"]
        if (
            kind not in ("manifest", "segment")
            or not _is_digest(digest)
            or type(size) is not int
            or size < 0
            or (kind == "manifest" and partition is not None)
            or (
                kind == "segment"
                and (
                    type(partition) is not int
                    or not 0 <= partition < _PARTITIONS
                    or size == 0
                    or size % _KEY_BYTES != 0
                )
            )
        ):
            raise QueueUnavailable("replica object descriptor invalid")
        key = (kind, digest)
        if key in seen:
            raise QueueUnavailable("replica receipt contains duplicate objects")
        seen.add(key)
        order.append(key)
        total += size
    if order != sorted(order) or total != payload["total_bytes"]:
        raise QueueUnavailable("replica receipt ordering or byte total mismatch")
    if ("manifest", payload["manifest_sha256"]) not in seen:
        raise QueueUnavailable("replica receipt omits its current manifest")
    return payload


def _load_receipt(replica_root: Path, replica_id: str) -> tuple[bytes, dict[str, Any]]:
    if _REPLICA_ID.fullmatch(replica_id) is None:
        raise ValueError("replica_id must be 32 lowercase hexadecimal characters")
    _plain_directory(replica_root)
    replicas_dir = replica_root / "replicas"
    replica_dir = replicas_dir / replica_id
    _plain_directory(replicas_dir)
    _plain_directory(replica_dir)
    _plain_directory(replica_dir / "objects")
    raw = _read_bytes(replica_dir / "RECEIPT.json", max_bytes=_MAX_RECEIPT_BYTES)
    payload = _strict_json(raw)
    if _canonical(payload) != raw:
        raise QueueUnavailable("replica receipt is not canonical")
    return raw, _validate_receipt(payload, replica_id)


def replicate_cold_snapshot(
    source_root: str | Path,
    replica_root: str | Path,
    *,
    namespace: str,
    binding: str,
    key_epoch: str,
    replica_id: str | None = None,
) -> VerifiedColdReplica:
    """Publish a verified cold snapshot into a new, non-reused replica namespace.

    The replica root must already exist (for example, the mounted NAS share).
    Failed attempts are deliberately left without RECEIPT.json; they are
    untrusted orphans and are never selected by restore. No old replica is
    overwritten or garbage-collected.
    """
    source = Path(source_root)
    destination_root = Path(replica_root)
    if not source.is_absolute() or not destination_root.is_absolute():
        raise ValueError("source and replica roots must be absolute")
    if replica_id is None:
        replica_id = secrets.token_hex(16)
    if _REPLICA_ID.fullmatch(replica_id) is None:
        raise ValueError("replica_id must be 32 lowercase hexadecimal characters")

    snapshot = ColdTombstoneSnapshot.open(
        source, namespace=namespace, binding=binding, key_epoch=key_epoch
    )
    _plain_directory(destination_root)
    replicas_dir = destination_root / "replicas"
    _plain_directory(replicas_dir, create=True)
    replica_dir = replicas_dir / replica_id
    try:
        replica_dir.mkdir(mode=0o755)
        _fsync_directory(replicas_dir)
    except OSError as exc:
        raise QueueUnavailable("replica attempt namespace already exists or is unavailable") from exc
    objects_dir = replica_dir / "objects"
    _plain_directory(objects_dir, create=True)

    records = _source_inventory(source, snapshot)
    for record in records:
        if record["kind"] == "manifest":
            source_path = _manifest_path(source, record["sha256"])
        else:
            source_path = _segment_path(source, record["sha256"])
        _copy_atomic(
            source_path,
            _object_path(replica_dir, record["kind"], record["sha256"]),
            expected_sha256=record["sha256"],
            expected_bytes=record["bytes"],
            sync_directory=False,
        )
    # The receipt is not published until this single directory barrier succeeds.
    _fsync_directory(objects_dir)

    current_manifest = snapshot.manifest
    payload = {
        "schema": _RECEIPT_SCHEMA,
        "replica_id": replica_id,
        "namespace": namespace,
        "binding": binding,
        "key_epoch": key_epoch,
        "manifest_sha256": snapshot.manifest_digest_sha256,
        "manifest_generation": current_manifest["generation"],
        "content_root_sha256": current_manifest["content_root_sha256"],
        "objects": records,
        "object_count": len(records),
        "total_bytes": sum(item["bytes"] for item in records),
    }
    receipt_raw = _canonical(payload)
    if len(receipt_raw) > _MAX_RECEIPT_BYTES:
        raise QueueUnavailable("replica receipt exceeds size limit")
    _write_atomic(replica_dir / "RECEIPT.json", receipt_raw)
    # This is a content verification only. The source snapshot is not an
    # independent freshness authority; only a separately provisioned witness
    # may supply the expected digest that anchors a later restore.
    verified = verify_cold_replica(destination_root, replica_id)
    return verified


def verify_cold_replica(
    replica_root: str | Path,
    replica_id: str,
    *,
    expected_manifest_sha256: str | None = None,
    expected_receipt_sha256: str | None = None,
) -> VerifiedColdReplica:
    """Re-hash every object and verify manifest ancestry and every segment.

    Supplying expected_manifest_sha256 binds the result to a digest obtained
    from an independent trusted witness. Without it, this proves byte
    integrity and internal lineage only, not freshness or authenticity.
    """
    root = Path(replica_root)
    if not root.is_absolute():
        raise ValueError("replica root must be absolute")
    if (
        expected_manifest_sha256 is not None
        and not _is_digest(expected_manifest_sha256)
    ):
        raise ValueError("expected_manifest_sha256 must be a SHA-256 digest")
    if (
        expected_receipt_sha256 is not None
        and not _is_digest(expected_receipt_sha256)
    ):
        raise ValueError("expected_receipt_sha256 must be a SHA-256 digest")
    raw, receipt = _load_receipt(root, replica_id)
    receipt_digest = hashlib.sha256(raw).hexdigest()
    if expected_receipt_sha256 is not None and receipt_digest != expected_receipt_sha256:
        raise QueueUnavailable("replica receipt differs from the trusted receipt digest")
    if (
        expected_manifest_sha256 is not None
        and receipt["manifest_sha256"] != expected_manifest_sha256
    ):
        raise QueueUnavailable("replica manifest differs from the trusted witness head")

    replica_dir = root / "replicas" / replica_id
    object_records = {
        (item["kind"], item["sha256"]): item for item in receipt["objects"]
    }

    manifest_records = {
        digest: item
        for (kind, digest), item in object_records.items()
        if kind == "manifest"
    }
    segment_records = {
        digest: item
        for (kind, digest), item in object_records.items()
        if kind == "segment"
    }
    current_digest = receipt["manifest_sha256"]
    expected_generation = receipt["manifest_generation"]
    used_manifests: set[str] = set()
    used_segments: dict[str, tuple[int, dict[str, Any], str]] = {}
    current_manifest: dict[str, Any] | None = None

    while True:
        record = manifest_records.get(current_digest)
        if record is None:
            raise QueueUnavailable("replica manifest ancestry is incomplete")
        manifest_raw = _read_bytes(
            _object_path(replica_dir, "manifest", current_digest),
            max_bytes=262144,
        )
        manifest = _validate_manifest(_strict_json(manifest_raw))
        if _canonical(manifest) != manifest_raw:
            raise QueueUnavailable("replica manifest is not canonical")
        if (
            hashlib.sha256(manifest_raw).hexdigest() != current_digest
            or manifest["namespace"] != receipt["namespace"]
            or manifest["binding"] != receipt["binding"]
            or manifest["key_epoch"] != receipt["key_epoch"]
            or manifest["generation"] != expected_generation
            or record["bytes"] != len(manifest_raw)
        ):
            raise QueueUnavailable("replica manifest identity or ancestry mismatch")
        if current_manifest is None:
            current_manifest = manifest
        used_manifests.add(current_digest)

        for partition_key, descriptor in manifest["segments"].items():
            partition = int(partition_key, 16)
            segment_digest = descriptor["sha256"]
            segment_record = segment_records.get(segment_digest)
            if (
                segment_record is None
                or segment_record["partition"] != partition
                or segment_record["bytes"] != descriptor["bytes"]
            ):
                raise QueueUnavailable("replica manifest references a missing segment")
            prior = used_segments.get(segment_digest)
            identity = (partition, dict(descriptor))
            expected_root = manifest["partition_roots_sha256"][partition_key]
            if prior is not None:
                if prior[:2] != identity or prior[2] != expected_root:
                    raise QueueUnavailable("replica segment is referenced inconsistently")
            else:
                actual_root = _verify_segment(
                    _object_path(replica_dir, "segment", segment_digest),
                    digest=segment_digest,
                    partition=partition,
                    descriptor=descriptor,
                    manifest=manifest,
                )
                used_segments[segment_digest] = (*identity, actual_root)

        if expected_generation == 0:
            if manifest["previous_manifest_sha256"] is not None:
                raise QueueUnavailable("replica genesis manifest has a predecessor")
            break
        previous = manifest["previous_manifest_sha256"]
        if not _is_digest(previous):
            raise QueueUnavailable("replica manifest chain is truncated")
        current_digest = previous
        expected_generation -= 1

    if (
        current_manifest is None
        or set(manifest_records) != used_manifests
        or set(segment_records) != set(used_segments)
        or current_manifest["content_root_sha256"] != receipt["content_root_sha256"]
        or current_manifest["generation"] != receipt["manifest_generation"]
    ):
        raise QueueUnavailable("replica receipt inventory does not match its manifests")

    return VerifiedColdReplica(
        replica_id=replica_id,
        receipt_sha256=receipt_digest,
        manifest_sha256=receipt["manifest_sha256"],
        manifest_generation=receipt["manifest_generation"],
        content_root_sha256=receipt["content_root_sha256"],
        object_count=receipt["object_count"],
        total_bytes=receipt["total_bytes"],
        freshness_anchored=expected_manifest_sha256 is not None,
        previous_manifest_sha256=current_manifest["previous_manifest_sha256"],
    )


def restore_cold_replica(
    replica_root: str | Path,
    replica_id: str,
    destination_root: str | Path,
    *,
    expected_manifest_sha256: str,
    expected_receipt_sha256: str,
) -> ColdTombstoneSnapshot:
    """Restore into a new local POSIX directory, anchored to trusted digests.

    Both the manifest and receipt digests must come from the external witness.
    Existing destinations are never overwritten. The replica is fully checked
    before staging, and the reconstructed snapshot is opened and checked
    before the directory is atomically renamed into place.
    """
    root = Path(replica_root)
    destination = Path(destination_root)
    if not root.is_absolute() or not destination.is_absolute():
        raise ValueError("replica and restore roots must be absolute")
    if not _is_digest(expected_manifest_sha256):
        raise ValueError("expected_manifest_sha256 must be a SHA-256 digest")
    if not _is_digest(expected_receipt_sha256):
        raise ValueError("expected_receipt_sha256 must be a SHA-256 digest")
    verified = verify_cold_replica(
        root,
        replica_id,
        expected_manifest_sha256=expected_manifest_sha256,
        expected_receipt_sha256=expected_receipt_sha256,
    )
    receipt_raw, receipt = _load_receipt(root, replica_id)
    if hashlib.sha256(receipt_raw).hexdigest() != verified.receipt_sha256:
        raise QueueUnavailable("replica receipt changed during restore")
    parent = destination.parent
    _plain_directory(parent)
    if destination.exists() or destination.is_symlink():
        raise QueueUnavailable("restore destination already exists")

    stage = Path(tempfile.mkdtemp(prefix=".cold-restore-", dir=parent))
    published = False
    completed = False
    try:
        segments_dir = stage / "segments"
        manifests_dir = stage / "manifests"
        segments_dir.mkdir(mode=0o700)
        manifests_dir.mkdir(mode=0o700)
        replica_dir = root / "replicas" / replica_id
        for item in receipt["objects"]:
            if item["kind"] == "manifest":
                target = _manifest_path(stage, item["sha256"])
            else:
                target = _segment_path(stage, item["sha256"])
            _copy_atomic(
                _object_path(replica_dir, item["kind"], item["sha256"]),
                target,
                expected_sha256=item["sha256"],
                expected_bytes=item["bytes"],
                mode=0o444,
                sync_directory=False,
            )
        _write_atomic(
            stage / "CURRENT",
            (receipt["manifest_sha256"] + "\n").encode("ascii"),
            mode=0o600,
        )
        _fsync_directory(segments_dir)
        _fsync_directory(manifests_dir)
        ColdTombstoneSnapshot.open(
            stage,
            namespace=receipt["namespace"],
            binding=receipt["binding"],
            key_epoch=receipt["key_epoch"],
        )
        if destination.exists() or destination.is_symlink():
            raise QueueUnavailable("restore destination appeared during publication")
        _rename_noreplace(stage, destination)
        published = True
        _fsync_directory(parent)
        restored = ColdTombstoneSnapshot.open(
            destination,
            namespace=receipt["namespace"],
            binding=receipt["binding"],
            key_epoch=receipt["key_epoch"],
        )
        if restored.manifest_digest_sha256 != verified.manifest_sha256:
            raise QueueUnavailable("restored snapshot differs from verified replica")
        completed = True
        return restored
    except QueueUnavailable:
        raise
    except OSError as exc:
        raise QueueUnavailable("cold replica restore failed") from exc
    finally:
        if published and not completed:
            shutil.rmtree(destination, ignore_errors=True)
        elif not published and stage.exists():
            shutil.rmtree(stage, ignore_errors=True)
