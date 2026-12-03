"""Immutable exact cold snapshots for binding-scoped HMAC tombstone keys.

Snapshots are content-addressed, fixed-width, sorted per-partition files. A
mutable CURRENT pointer is published only after all immutable files are durable.
The pointer and manifest are not authenticated or rollback-resistant; an
external monotonic witness must anchor the manifest digest before any hot-index
reclamation can be considered.
"""

from __future__ import annotations

import fcntl
import hashlib
import heapq
import itertools
import json
import mmap
import os
import re
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping

from .heavy_task_queue import QueueUnavailable

_MANIFEST_SCHEMA = "heavy-cold-tombstone-manifest.v1"
_PARTITIONS = 256
_KEY_BYTES = 32
_MAX_COUNTER = (1 << 63) - 1
_HEX = re.compile(r"[0-9a-f]{64}\Z")
_NAMESPACE = re.compile(r"[a-z][a-z0-9_]{0,27}\Z")
_MANIFEST_FIELDS = frozenset(
    {
        "schema",
        "namespace",
        "binding",
        "key_epoch",
        "generation",
        "previous_manifest_sha256",
        "partition_count",
        "tombstone_count",
        "partition_counts",
        "partition_roots_sha256",
        "content_root_sha256",
        "segments",
    }
)
_SEGMENT_FIELDS = frozenset({"sha256", "count", "bytes", "min_key_hex", "max_key_hex"})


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
        raise QueueUnavailable("cold manifest is not canonical JSON data") from exc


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
    try:
        return json.loads(
            raw.decode("utf-8", errors="strict"),
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_constant,
        )
    except (UnicodeError, ValueError, TypeError, RecursionError) as exc:
        raise QueueUnavailable("cold manifest JSON invalid") from exc


def _is_digest(value: Any) -> bool:
    return isinstance(value, str) and _HEX.fullmatch(value) is not None


def _partition_key(partition: int) -> str:
    return f"{partition:02x}"


def _empty_partition_root(namespace: str, binding: str, partition: int) -> str:
    digest = hashlib.sha256()
    digest.update(b"heavy-exact-tombstone-partition.v1\0")
    digest.update(namespace.encode("ascii"))
    digest.update(bytes.fromhex(binding))
    digest.update(bytes((partition,)))
    return digest.hexdigest()


def _content_root_sha256(
    namespace: str,
    binding: str,
    partition_roots_sha256: Mapping[str, str],
) -> str:
    root = hashlib.sha256()
    root.update(b"heavy-exact-tombstone-index-root.v1\0")
    root.update(namespace.encode("ascii"))
    root.update(bytes.fromhex(binding))
    root.update(_PARTITIONS.to_bytes(2, "big"))
    for partition in range(_PARTITIONS):
        root.update(bytes((partition,)))
        root.update(bytes.fromhex(partition_roots_sha256[_partition_key(partition)]))
    return root.hexdigest()


def _ensure_directory(path: Path, *, create: bool) -> None:
    if create:
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            pass
    try:
        info = path.lstat()
    except OSError as exc:
        raise QueueUnavailable("cold store directory unavailable") from exc
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o022
    ):
        raise QueueUnavailable("cold store directory is not privately owned")


def _read_regular_file(
    path: Path,
    *,
    immutable: bool,
    max_bytes: int | None = None,
) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise QueueUnavailable("cold store file unavailable") from exc
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o022
            or (immutable and info.st_mode & 0o222)
            or (max_bytes is not None and info.st_size > max_bytes)
        ):
            raise QueueUnavailable("cold store file ownership or mode invalid")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read() if max_bytes is None else stream.read(max_bytes + 1)
        if max_bytes is not None and len(data) > max_bytes:
            raise QueueUnavailable("cold store file exceeds size limit")
        return data
    finally:
        os.close(fd)


def _hash_file(path: Path) -> tuple[str, int]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise QueueUnavailable("cold segment unavailable") from exc
    digest = hashlib.sha256()
    size = 0
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o222
        ):
            raise QueueUnavailable("cold segment is not immutable and owner-controlled")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
                size += len(chunk)
    finally:
        os.close(fd)
    return digest.hexdigest(), size


def _fsync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def _writer_lock(root: Path):
    """Serialize local compaction writers; cross-host CAS remains external."""
    path = root / ".cold-writer.lock"
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as exc:
        raise QueueUnavailable("cold writer lock unavailable") from exc
    locked = False
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
        ):
            raise QueueUnavailable("cold writer lock ownership or mode invalid")
        fcntl.flock(fd, fcntl.LOCK_EX)
        locked = True
        yield
    finally:
        try:
            if locked:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _install_immutable_file(directory: Path, filename: str, content: bytes) -> None:
    fd, temporary_name = tempfile.mkstemp(prefix=".cold-tmp-", dir=directory)
    temporary = Path(temporary_name)
    target = directory / filename
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fchmod(stream.fileno(), 0o444)
            os.fsync(stream.fileno())
        try:
            os.link(temporary, target, follow_symlinks=False)
        except FileExistsError:
            existing_digest, existing_size = _hash_file(target)
            if (
                existing_digest != hashlib.sha256(content).hexdigest()
                or existing_size != len(content)
            ):
                raise QueueUnavailable("content-addressed cold file collision")
        _fsync_directory(directory)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _publish_current(root: Path, manifest_digest: str) -> None:
    current = root / "CURRENT"
    if current.exists() or current.is_symlink():
        info = current.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o022
        ):
            raise QueueUnavailable("cold CURRENT pointer is not a regular owned file")
    fd, temporary_name = tempfile.mkstemp(prefix=".current-tmp-", dir=root)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write((manifest_digest + "\n").encode("ascii"))
            stream.flush()
            os.fchmod(stream.fileno(), 0o600)
            os.fsync(stream.fileno())
        os.replace(temporary, current)
        _fsync_directory(root)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _validate_manifest(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict) or set(payload) != _MANIFEST_FIELDS:
        raise QueueUnavailable("cold manifest schema mismatch")
    if (
        payload["schema"] != _MANIFEST_SCHEMA
        or not isinstance(payload["namespace"], str)
        or _NAMESPACE.fullmatch(payload["namespace"]) is None
        or not _is_digest(payload["binding"])
        or not _is_digest(payload["key_epoch"])
        or type(payload["generation"]) is not int
        or not 0 <= payload["generation"] <= _MAX_COUNTER
        or type(payload["partition_count"]) is not int
        or payload["partition_count"] != _PARTITIONS
        or type(payload["tombstone_count"]) is not int
        or not 0 <= payload["tombstone_count"] <= _MAX_COUNTER
    ):
        raise QueueUnavailable("cold manifest fields invalid")

    previous = payload["previous_manifest_sha256"]
    if payload["generation"] == 0:
        if previous is not None:
            raise QueueUnavailable("cold genesis manifest cannot have a predecessor")
    elif not _is_digest(previous):
        raise QueueUnavailable("cold manifest predecessor invalid")

    counts = payload["partition_counts"]
    roots = payload["partition_roots_sha256"]
    segments = payload["segments"]
    expected_keys = {_partition_key(partition) for partition in range(_PARTITIONS)}
    if (
        not isinstance(counts, dict)
        or set(counts) != expected_keys
        or any(
            type(value) is not int or not 0 <= value <= _MAX_COUNTER
            for value in counts.values()
        )
        or sum(counts.values()) != payload["tombstone_count"]
        or not isinstance(roots, dict)
        or set(roots) != expected_keys
        or any(not _is_digest(value) for value in roots.values())
        or not isinstance(segments, dict)
        or set(segments) != {key for key, value in counts.items() if value > 0}
    ):
        raise QueueUnavailable("cold manifest partition inventory invalid")

    for key, descriptor in segments.items():
        if not isinstance(descriptor, dict) or set(descriptor) != _SEGMENT_FIELDS:
            raise QueueUnavailable("cold segment descriptor schema mismatch")
        partition = int(key, 16)
        if (
            not _is_digest(descriptor["sha256"])
            or type(descriptor["count"]) is not int
            or descriptor["count"] != counts[key]
            or type(descriptor["bytes"]) is not int
            or descriptor["bytes"] != counts[key] * _KEY_BYTES
            or not _is_digest(descriptor["min_key_hex"])
            or not _is_digest(descriptor["max_key_hex"])
            or descriptor["min_key_hex"] > descriptor["max_key_hex"]
            or descriptor["min_key_hex"][:2] != key
            or descriptor["max_key_hex"][:2] != key
            or partition < 0
        ):
            raise QueueUnavailable("cold segment descriptor invalid")

    expected_root = _content_root_sha256(
        payload["namespace"], payload["binding"], roots
    )
    if expected_root != payload["content_root_sha256"]:
        raise QueueUnavailable("cold manifest aggregate root mismatch")
    for partition in range(_PARTITIONS):
        key = _partition_key(partition)
        if counts[key] == 0 and roots[key] != _empty_partition_root(
            payload["namespace"], payload["binding"], partition
        ):
            raise QueueUnavailable("cold empty partition root mismatch")
    return payload


def _validate_segment_fd(
    fd: int,
    *,
    partition: int,
    descriptor: Mapping[str, Any],
    namespace: str,
    binding: str,
) -> tuple[tuple[int, int, int, int, int], str]:
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o222
        or info.st_size != descriptor["bytes"]
    ):
        raise QueueUnavailable("cold segment ownership, mode, or size invalid")
    digest = hashlib.sha256()
    partition_digest = hashlib.sha256()
    partition_digest.update(b"heavy-exact-tombstone-partition.v1\0")
    partition_digest.update(namespace.encode("ascii"))
    partition_digest.update(bytes.fromhex(binding))
    partition_digest.update(bytes((partition,)))
    count = 0
    previous = None
    first = None
    last = None
    with os.fdopen(os.dup(fd), "rb") as stream:
        while key := stream.read(_KEY_BYTES):
            if (
                len(key) != _KEY_BYTES
                or key[0] != partition
                or (previous is not None and key <= previous)
            ):
                raise QueueUnavailable("cold segment keys are malformed or unsorted")
            digest.update(key)
            partition_digest.update(key)
            previous = key
            first = key if first is None else first
            last = key
            count += 1
    if (
        count != descriptor["count"]
        or digest.hexdigest() != descriptor["sha256"]
        or first is None
        or last is None
        or first.hex() != descriptor["min_key_hex"]
        or last.hex() != descriptor["max_key_hex"]
    ):
        raise QueueUnavailable("cold segment digest, count, or bounds mismatch")
    signature = (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )
    return signature, partition_digest.hexdigest()


class ColdTombstoneSnapshot:
    """Verified snapshot of immutable sorted key segments and a manifest."""

    def __init__(self, root: Path, manifest: dict[str, Any], digest: str):
        self.root = root
        self._manifest = manifest
        self.manifest_digest_sha256 = digest
        self._segment_signatures: dict[str, tuple[int, int, int, int, int]] = {}

    @property
    def manifest(self) -> dict[str, Any]:
        return _strict_json(_canonical(self._manifest))

    @classmethod
    def open(
        cls,
        root: str | Path,
        *,
        namespace: str,
        binding: str,
        key_epoch: str,
    ) -> ColdTombstoneSnapshot:
        root_path = Path(root)
        if not root_path.is_absolute():
            raise ValueError("cold store root must be absolute")
        _ensure_directory(root_path, create=False)
        segments_dir = root_path / "segments"
        manifests_dir = root_path / "manifests"
        _ensure_directory(segments_dir, create=False)
        _ensure_directory(manifests_dir, create=False)
        current_raw = _read_regular_file(
            root_path / "CURRENT", immutable=False, max_bytes=80
        )
        try:
            current_text = current_raw.decode("ascii")
        except UnicodeError as exc:
            raise QueueUnavailable("cold CURRENT pointer encoding invalid") from exc
        if not current_text.endswith("\n"):
            raise QueueUnavailable("cold CURRENT pointer is not newline terminated")
        digest = current_text[:-1]
        if not _is_digest(digest):
            raise QueueUnavailable("cold CURRENT pointer digest invalid")

        manifest_path = manifests_dir / f"{digest}.json"
        manifest_raw = _read_regular_file(
            manifest_path, immutable=True, max_bytes=262144
        )
        if hashlib.sha256(manifest_raw).hexdigest() != digest:
            raise QueueUnavailable("cold manifest content address mismatch")
        payload = _strict_json(manifest_raw)
        if _canonical(payload) != manifest_raw:
            raise QueueUnavailable("cold manifest encoding is not canonical")
        manifest = _validate_manifest(payload)
        if (
            manifest["namespace"] != namespace
            or manifest["binding"] != binding
            or manifest["key_epoch"] != key_epoch
        ):
            raise QueueUnavailable("cold manifest identity or key epoch mismatch")

        if manifest["generation"] > 0:
            previous_path = manifests_dir / (
                f"{manifest['previous_manifest_sha256']}.json"
            )
            previous_raw = _read_regular_file(
                previous_path, immutable=True, max_bytes=262144
            )
            if hashlib.sha256(previous_raw).hexdigest() != manifest[
                "previous_manifest_sha256"
            ]:
                raise QueueUnavailable(
                    "cold predecessor manifest content address mismatch"
                )
            previous_payload = _strict_json(previous_raw)
            if _canonical(previous_payload) != previous_raw:
                raise QueueUnavailable("cold predecessor manifest is not canonical")
            previous = _validate_manifest(previous_payload)
            if (
                previous["generation"] + 1 != manifest["generation"]
                or previous["namespace"] != namespace
                or previous["binding"] != binding
                or previous["key_epoch"] != key_epoch
            ):
                raise QueueUnavailable("cold manifest predecessor chain mismatch")

        snapshot = cls(root_path, manifest, digest)
        for key, descriptor in manifest["segments"].items():
            snapshot._verify_segment(key, descriptor)
        latest_pointer = _read_regular_file(
            root_path / "CURRENT", immutable=False, max_bytes=80
        )
        if latest_pointer != current_raw:
            raise QueueUnavailable("cold CURRENT pointer changed during snapshot open")
        return snapshot

    def _segment_path(self, partition_key: str) -> Path:
        descriptor = self._manifest["segments"].get(partition_key)
        if descriptor is None:
            raise QueueUnavailable("cold partition has no segment")
        return self.root / "segments" / f"{descriptor['sha256']}.keys"

    def _verify_segment(
        self, partition_key: str, descriptor: Mapping[str, Any]
    ) -> tuple[int, int, int, int, int]:
        partition = int(partition_key, 16)
        path = self.root / "segments" / f"{descriptor['sha256']}.keys"
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except OSError as exc:
            raise QueueUnavailable("cold segment cannot be opened safely") from exc
        try:
            signature, partition_root = _validate_segment_fd(
                fd,
                partition=partition,
                descriptor=descriptor,
                namespace=self._manifest["namespace"],
                binding=self._manifest["binding"],
            )
            expected_root = self._manifest["partition_roots_sha256"][partition_key]
            if partition_root != expected_root:
                raise QueueUnavailable("cold segment partition root mismatch")
        finally:
            os.close(fd)
        self._segment_signatures[partition_key] = signature
        return signature

    def _open_segment(self, partition_key: str) -> int:
        descriptor = self._manifest["segments"].get(partition_key)
        if descriptor is None:
            raise QueueUnavailable("cold partition has no segment")
        path = self._segment_path(partition_key)
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except OSError as exc:
            raise QueueUnavailable("cold segment cannot be opened safely") from exc
        info = os.fstat(fd)
        signature = (
            info.st_dev,
            info.st_ino,
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
        )
        if self._segment_signatures.get(partition_key) != signature:
            try:
                verified_signature, partition_root = _validate_segment_fd(
                    fd,
                    partition=int(partition_key, 16),
                    descriptor=descriptor,
                    namespace=self._manifest["namespace"],
                    binding=self._manifest["binding"],
                )
                expected_root = self._manifest["partition_roots_sha256"][partition_key]
                if partition_root != expected_root:
                    raise QueueUnavailable("cold segment partition root mismatch")
                self._segment_signatures[partition_key] = verified_signature
                os.lseek(fd, 0, os.SEEK_SET)
            except Exception:
                os.close(fd)
                raise
        return fd

    def iter_partition(self, partition: int) -> Iterator[bytes]:
        if type(partition) is not int or not 0 <= partition < _PARTITIONS:
            raise ValueError("invalid cold partition")
        key = _partition_key(partition)
        if key not in self._manifest["segments"]:
            return
        fd = self._open_segment(key)
        with os.fdopen(fd, "rb") as stream:
            while item := stream.read(_KEY_BYTES):
                if len(item) != _KEY_BYTES:
                    raise QueueUnavailable("cold segment ended mid-key")
                yield item

    def contains(self, key: bytes) -> bool:
        if type(key) is not bytes or len(key) != _KEY_BYTES:
            raise ValueError("cold tombstone key must be exactly 32 bytes")
        partition_key = _partition_key(key[0])
        descriptor = self._manifest["segments"].get(partition_key)
        if descriptor is None:
            return False
        fd = self._open_segment(partition_key)
        try:
            with mmap.mmap(fd, 0, access=mmap.ACCESS_READ) as data:
                low = 0
                high = descriptor["count"]
                while low < high:
                    middle = (low + high) // 2
                    candidate = data[
                        middle * _KEY_BYTES : (middle + 1) * _KEY_BYTES
                    ]
                    if candidate < key:
                        low = middle + 1
                    else:
                        high = middle
                start = low * _KEY_BYTES
                return (
                    low < descriptor["count"]
                    and data[start : start + _KEY_BYTES] == key
                )
        finally:
            os.close(fd)

    def audit(self) -> dict[str, Any]:
        return {
            "status": "verified",
            "namespace": self._manifest["namespace"],
            "binding": self._manifest["binding"],
            "partition_count": _PARTITIONS,
            "active_partitions": len(self._manifest["segments"]),
            "rows": self._manifest["tombstone_count"],
            "key_payload_bytes": self._manifest["tombstone_count"] * _KEY_BYTES,
            "partition_rows": {
                int(key, 16): value
                for key, value in self._manifest["partition_counts"].items()
                if value
            },
            "partition_roots_sha256": dict(self._manifest["partition_roots_sha256"]),
            "content_root_sha256": self.manifest["content_root_sha256"],
            "manifest_sha256": self.manifest_digest_sha256,
            "manifest_generation": self._manifest["generation"],
            "manifest_authentic": False,
            "root_authentic": False,
            "external_monotonic_anchor": False,
            "exact": True,
            "false_positive_possible": False,
        }


def _merge_unique(*streams: Iterable[bytes]) -> Iterator[bytes]:
    previous = None
    for key in heapq.merge(*streams):
        if key != previous:
            yield key
            previous = key


def _write_segment(
    segments_dir: Path,
    *,
    partition: int,
    keys: Iterable[bytes],
    namespace: str,
    binding: str,
) -> tuple[dict[str, Any] | None, str, int]:
    fd, temporary_name = tempfile.mkstemp(prefix=".segment-tmp-", dir=segments_dir)
    temporary = Path(temporary_name)
    payload_digest = hashlib.sha256()
    partition_digest = hashlib.sha256()
    partition_digest.update(b"heavy-exact-tombstone-partition.v1\0")
    partition_digest.update(namespace.encode("ascii"))
    partition_digest.update(bytes.fromhex(binding))
    partition_digest.update(bytes((partition,)))
    count = 0
    first = None
    last = None
    previous = None
    try:
        with os.fdopen(fd, "wb") as stream:
            for key in keys:
                if (
                    type(key) is not bytes
                    or len(key) != _KEY_BYTES
                    or key[0] != partition
                    or (previous is not None and key <= previous)
                ):
                    raise QueueUnavailable("cold segment input is invalid or unsorted")
                stream.write(key)
                payload_digest.update(key)
                partition_digest.update(key)
                previous = key
                first = key if first is None else first
                last = key
                count += 1
            stream.flush()
            os.fchmod(stream.fileno(), 0o444)
            os.fsync(stream.fileno())
        partition_root = partition_digest.hexdigest()
        if count == 0:
            temporary.unlink()
            return None, partition_root, 0
        assert first is not None and last is not None
        digest = payload_digest.hexdigest()
        filename = f"{digest}.keys"
        target = segments_dir / filename
        try:
            os.link(temporary, target, follow_symlinks=False)
        except FileExistsError:
            existing_digest, existing_size = _hash_file(target)
            if existing_digest != digest or existing_size != count * _KEY_BYTES:
                raise QueueUnavailable("cold segment content-address collision")
        _fsync_directory(segments_dir)
        descriptor = {
            "sha256": digest,
            "count": count,
            "bytes": count * _KEY_BYTES,
            "min_key_hex": first.hex(),
            "max_key_hex": last.hex(),
        }
        return descriptor, partition_root, count
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def compact_partitioned_index_to_cold(
    root: str | Path,
    index,
    connection,
    *,
    key_epoch: str,
) -> ColdTombstoneSnapshot:
    """Stream the exact index plus prior cold keys into a new immutable snapshot.

    The source SQLite index is never modified. Existing cold keys and current
    index keys are merged as a set, so overlap is harmless and no tombstone is
    lost when the SQLite index is used as a hot delta.
    """
    root_path = Path(root)
    if not root_path.is_absolute():
        raise ValueError("cold store root must be absolute")
    if not connection.in_transaction:
        raise QueueUnavailable(
            "cold snapshot requires a stable source read transaction"
        )
    audit = index.audit(connection)
    namespace = audit.get("namespace")
    binding = audit.get("binding")
    if (
        audit.get("status") != "verified"
        or audit.get("partition_count") != _PARTITIONS
        or audit.get("root_authentic") is not False
        or audit.get("external_monotonic_anchor") is not False
        or audit.get("exact") is not True
        or audit.get("false_positive_possible") is not False
        or not isinstance(namespace, str)
        or _NAMESPACE.fullmatch(namespace) is None
        or not _is_digest(binding)
        or not _is_digest(key_epoch)
    ):
        raise QueueUnavailable("verified exact partitioned-index audit required")

    if root_path.exists() or root_path.is_symlink():
        _ensure_directory(root_path, create=False)
    else:
        root_path.mkdir(mode=0o700, parents=True)
        _ensure_directory(root_path, create=False)
    segments_dir = root_path / "segments"
    manifests_dir = root_path / "manifests"
    _ensure_directory(segments_dir, create=True)
    _ensure_directory(manifests_dir, create=True)

    with _writer_lock(root_path):
        previous_snapshot = None
        current_path = root_path / "CURRENT"
        if current_path.exists() or current_path.is_symlink():
            previous_snapshot = ColdTombstoneSnapshot.open(
                root_path, namespace=namespace, binding=binding, key_epoch=key_epoch
            )

        groups = iter(
            itertools.groupby(index.iter_keys(connection), key=lambda item: item[0])
        )
        current_group = None
        segments: dict[str, dict[str, Any]] = {}
        counts = {_partition_key(partition): 0 for partition in range(_PARTITIONS)}
        roots: dict[str, str] = {}
        total = 0

        for partition in range(_PARTITIONS):
            if current_group is None:
                current_group = next(groups, None)
            hot_keys: Iterable[bytes] = ()
            if current_group is not None:
                group_partition, group_keys = current_group
                if group_partition < partition:
                    raise QueueUnavailable(
                        "source index iterator partition order invalid"
                    )
                if group_partition == partition:
                    hot_keys = group_keys
                    current_group = None
            cold_keys = (
                previous_snapshot.iter_partition(partition)
                if previous_snapshot is not None
                else iter(())
            )
            descriptor, partition_root, count = _write_segment(
                segments_dir,
                partition=partition,
                keys=_merge_unique(cold_keys, hot_keys),
                namespace=namespace,
                binding=binding,
            )
            key = _partition_key(partition)
            roots[key] = partition_root
            counts[key] = count
            total += count
            if descriptor is not None:
                segments[key] = descriptor

        if current_group is not None or next(groups, None) is not None:
            raise QueueUnavailable("source index contains an out-of-range partition")

        generation = (
            previous_snapshot.manifest["generation"] + 1
            if previous_snapshot is not None
            else 0
        )
        previous_digest = (
            previous_snapshot.manifest_digest_sha256
            if previous_snapshot is not None
            else None
        )
        manifest = {
            "schema": _MANIFEST_SCHEMA,
            "namespace": namespace,
            "binding": binding,
            "key_epoch": key_epoch,
            "generation": generation,
            "previous_manifest_sha256": previous_digest,
            "partition_count": _PARTITIONS,
            "tombstone_count": total,
            "partition_counts": counts,
            "partition_roots_sha256": roots,
            "content_root_sha256": _content_root_sha256(namespace, binding, roots),
            "segments": segments,
        }
        _validate_manifest(manifest)
        manifest_raw = _canonical(manifest)
        manifest_digest = hashlib.sha256(manifest_raw).hexdigest()
        _install_immutable_file(
            manifests_dir, f"{manifest_digest}.json", manifest_raw
        )
        _publish_current(root_path, manifest_digest)
        return ColdTombstoneSnapshot.open(
            root_path, namespace=namespace, binding=binding, key_epoch=key_epoch
        )
