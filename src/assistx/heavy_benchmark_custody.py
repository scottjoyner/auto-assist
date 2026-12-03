"""Encrypted, owner-only local key custody for synthetic benchmarks.

The manifest is local-only and never belongs on the NAS. A passphrase-derived
AES-256-GCM key protects all synthetic benchmark secrets. This is research
custody, not production KMS, independent operator custody, or authorization.
"""

import base64
import fcntl
import hashlib
import json
import math
import os
import secrets
import stat
import subprocess
import time
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .heavy_task_queue import QueueUnavailable

_SCHEMA = "heavy-benchmark-key-custody.v1"
_ITERATIONS = 600_000
_MAX_MANIFEST_BYTES = 1_048_576
_LOCAL_FILESYSTEMS = {"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "f2fs"}
_KEY_NAMES = frozenset({"owner", "transport", "archive", "encryption"})
_MANIFEST = ".benchmark-key-custody.json"


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def is_local_persistent_path(path):
    """Accept only allowlisted persistent filesystems backed by /dev devices."""
    path = Path(path)
    if not path.is_absolute():
        return False
    try:
        result = subprocess.run(
            ["findmnt", "-rn", "-o", "FSTYPE,SOURCE", "-T", str(path)],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    fields = result.stdout.strip().split()
    return (
        result.returncode == 0
        and len(fields) == 2
        and fields[0] in _LOCAL_FILESYSTEMS
        and fields[1].startswith("/dev/")
    )


def _open_private_directory(path):
    """Open every path component without following symlinks."""
    path = Path(path)
    if not path.is_absolute() or len(path.parts) < 2:
        raise QueueUnavailable("benchmark custody root must be an absolute directory")
    uid = os.geteuid()
    traversal_flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open("/", traversal_flags)
    try:
        components = path.parts[1:]
        for index, component in enumerate(components):
            if component in ("", ".", ".."):
                raise QueueUnavailable("benchmark custody path is not canonical")
            final = index == len(components) - 1
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC if final else traversal_flags
            child = os.open(component, flags, dir_fd=fd)
            info = os.fstat(child)
            safe_ancestor = not info.st_mode & 0o022 or bool(info.st_mode & stat.S_ISVTX)
            safe_final = info.st_uid == uid and stat.S_IMODE(info.st_mode) == 0o700
            if not stat.S_ISDIR(info.st_mode) or not (safe_final if final else safe_ancestor):
                os.close(child)
                raise QueueUnavailable("benchmark custody directory ancestry is unsafe")
            os.close(fd)
            fd = child
        return fd
    except OSError as exc:
        os.close(fd)
        raise QueueUnavailable("benchmark custody directory ancestry is unsafe") from exc
    except BaseException:
        os.close(fd)
        raise


def _acquire_run_lock(directory_fd):
    """Hold one nonblocking writer lease for the lifetime of a benchmark run."""
    name = ".benchmark-key-custody.lock"
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC
    created = False
    try:
        try:
            fd = os.open(
                name,
                flags | os.O_CREAT | os.O_EXCL,
                0o600,
                dir_fd=directory_fd,
            )
            created = True
        except FileExistsError:
            fd = os.open(name, flags, dir_fd=directory_fd)
    except OSError as exc:
        raise QueueUnavailable("benchmark custody lock unavailable") from exc
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_nlink != 1
        ):
            raise QueueUnavailable("benchmark custody lock permissions invalid")
        if created:
            os.fsync(directory_fd)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise QueueUnavailable("benchmark custody already in use") from exc
        return fd
    except BaseException:
        os.close(fd)
        raise


def _manifest_location(path, root):
    root = Path(root)
    path = Path(path)
    if not root.is_absolute() or not path.is_absolute():
        raise ValueError("benchmark custody paths must be absolute")
    root = Path(os.path.abspath(root))
    path = Path(os.path.abspath(path))
    if path.parent != root or path.name != _MANIFEST:
        raise ValueError("key manifest must live directly inside the local benchmark root")
    return path


def _read_manifest(directory_fd):
    try:
        fd = os.open(
            _MANIFEST,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=directory_fd,
        )
    except OSError as exc:
        raise QueueUnavailable("benchmark key manifest unavailable") from exc
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid != os.geteuid()
            or stat.S_IMODE(before.st_mode) != 0o600
            or before.st_nlink != 1
            or not 1 <= before.st_size <= _MAX_MANIFEST_BYTES
        ):
            raise QueueUnavailable("benchmark key manifest custody invalid")
        raw = stream.read(_MAX_MANIFEST_BYTES + 1)
        after = os.fstat(stream.fileno())
    try:
        named = os.stat(_MANIFEST, dir_fd=directory_fd, follow_symlinks=False)
    except OSError as exc:
        raise QueueUnavailable("benchmark key manifest name changed") from exc
    if (
        len(raw) > _MAX_MANIFEST_BYTES
        or (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino)
        or (before.st_dev, before.st_ino) != (named.st_dev, named.st_ino)
    ):
        raise QueueUnavailable("benchmark key manifest changed during read")
    return raw


def _write_all(fd, raw):
    view = memoryview(raw)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short write to benchmark key manifest")
        view = view[written:]


def _atomic_write(directory_fd, raw, *, create):
    """Publish a private manifest atomically and durably within its directory."""
    temporary = ".key-custody-" + secrets.token_hex(12)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(temporary, flags, 0o600, dir_fd=directory_fd)
    try:
        os.fchmod(fd, 0o600)
        _write_all(fd, raw)
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        if create:
            try:
                os.link(
                    temporary,
                    _MANIFEST,
                    src_dir_fd=directory_fd,
                    dst_dir_fd=directory_fd,
                    follow_symlinks=False,
                )
            except FileExistsError as exc:
                raise QueueUnavailable("benchmark key manifest already exists") from exc
            os.unlink(temporary, dir_fd=directory_fd)
        else:
            try:
                current = os.stat(_MANIFEST, dir_fd=directory_fd, follow_symlinks=False)
            except OSError as exc:
                raise QueueUnavailable("benchmark key manifest disappeared") from exc
            if (
                not stat.S_ISREG(current.st_mode)
                or current.st_uid != os.geteuid()
                or stat.S_IMODE(current.st_mode) != 0o600
                or current.st_nlink != 1
            ):
                raise QueueUnavailable("existing benchmark manifest custody invalid")
            os.rename(
                temporary,
                _MANIFEST,
                src_dir_fd=directory_fd,
                dst_dir_fd=directory_fd,
            )
        os.fsync(directory_fd)
    finally:
        try:
            os.unlink(temporary, dir_fd=directory_fd)
        except FileNotFoundError:
            pass


class BenchmarkKeyCustody:
    """Authenticated synthetic keys plus a local benchmark identity envelope."""

    def __init__(
        self,
        path,
        root,
        replica,
        payload,
        salt,
        wrapping_key,
        directory_fd,
        lock_fd,
    ):
        self.path = Path(path)
        self.root = Path(root)
        self.replica = Path(replica)
        self.payload = payload
        self._salt = salt
        self._wrapping_key = wrapping_key
        self._directory_fd = directory_fd
        self._lock_fd = lock_fd

    @staticmethod
    def _derive(passphrase, salt):
        if not isinstance(passphrase, str) or not 16 <= len(passphrase) <= 4096:
            raise ValueError("benchmark custody passphrase must be 16 to 4096 characters")
        return hashlib.pbkdf2_hmac(
            "sha256",
            passphrase.encode("utf-8"),
            salt,
            _ITERATIONS,
            dklen=32,
        )

    @staticmethod
    def _aad(run_id, root, replica):
        return _canonical(
            {
                "schema": _SCHEMA,
                "run_id": run_id,
                "root": str(root),
                "replica": str(replica),
            }
        ).encode()

    @staticmethod
    def _paths(root, replica):
        root = Path(root)
        replica = Path(replica)
        if not root.is_absolute() or not replica.is_absolute():
            raise ValueError("benchmark root and NAS replica paths must be absolute")
        root = Path(os.path.abspath(root))
        replica = Path(os.path.abspath(replica))
        if root == replica or root in replica.parents or replica in root.parents:
            raise ValueError("benchmark root and NAS replica must be independent paths")
        return root, replica

    @staticmethod
    def _policy(cycles, tasks_per_cycle):
        if (
            type(cycles) is not int
            or not 2 <= cycles <= 1200
            or type(tasks_per_cycle) is not int
            or not 34 <= tasks_per_cycle <= 300
            or cycles * tasks_per_cycle > 360_000
        ):
            raise ValueError("bounded synthetic benchmark policy required")

    @classmethod
    def create(
        cls,
        path,
        *,
        root,
        replica,
        cycles,
        tasks_per_cycle,
        passphrase,
        local_storage_check=is_local_persistent_path,
    ):
        root, replica = cls._paths(root, replica)
        cls._policy(cycles, tasks_per_cycle)
        path = _manifest_location(path, root)
        directory_fd = _open_private_directory(root)
        lock_fd = None
        try:
            if local_storage_check(root) is not True:
                raise QueueUnavailable("benchmark key custody requires local persistent storage")
            lock_fd = _acquire_run_lock(directory_fd)
            try:
                os.stat(_MANIFEST, dir_fd=directory_fd, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise QueueUnavailable("benchmark key manifest already exists")
            now = time.time()
            payload = {
                "schema": _SCHEMA,
                "run_id": secrets.token_hex(16),
                "root": str(root),
                "replica": str(replica),
                "cycles": cycles,
                "tasks_per_cycle": tasks_per_cycle,
                "seed": secrets.token_hex(16),
                "replica_id": "synthetic-" + secrets.token_hex(12),
                "keys": {name: secrets.token_hex(32) for name in sorted(_KEY_NAMES)},
                "phase": "running",
                "created_at": now,
                "final": None,
                "progress": {
                    "cycle_reports": [],
                    "elapsed_seconds": 0.0,
                    "active_started_at": now,
                    "resume_count": 0,
                    "cursor": 0,
                    "archive_cursor": 0,
                    "retention_cursor": 0,
                    "copy_total": 0.0,
                    "retention_total": 0.0,
                },
            }
            salt = secrets.token_bytes(16)
            wrapping_key = cls._derive(passphrase, salt)
            instance = cls(
                path,
                root,
                replica,
                payload,
                salt,
                wrapping_key,
                directory_fd,
                lock_fd,
            )
            instance._validate_payload(cycles=cycles, tasks_per_cycle=tasks_per_cycle)
            instance.save(create=True)
            return instance
        except BaseException:
            if lock_fd is not None:
                os.close(lock_fd)
            os.close(directory_fd)
            raise

    @classmethod
    def load(
        cls,
        path,
        *,
        root,
        replica,
        cycles,
        tasks_per_cycle,
        passphrase,
        local_storage_check=is_local_persistent_path,
    ):
        root, replica = cls._paths(root, replica)
        cls._policy(cycles, tasks_per_cycle)
        path = _manifest_location(path, root)
        directory_fd = _open_private_directory(root)
        lock_fd = None
        try:
            if local_storage_check(root) is not True:
                raise QueueUnavailable("benchmark key custody is not on local persistent storage")
            lock_fd = _acquire_run_lock(directory_fd)
            envelope = json.loads(_read_manifest(directory_fd))
            if (
                not isinstance(envelope, dict)
                or set(envelope) != {"schema", "run_id", "kdf", "aead", "nonce", "ciphertext"}
                or envelope["schema"] != _SCHEMA
                or not isinstance(envelope["run_id"], str)
                or not isinstance(envelope["kdf"], dict)
                or set(envelope["kdf"]) != {"name", "iterations", "salt"}
                or envelope["kdf"]["name"] != "pbkdf2-hmac-sha256"
                or envelope["kdf"]["iterations"] != _ITERATIONS
                or envelope["aead"] != "AES-256-GCM"
            ):
                raise ValueError("manifest envelope")
            salt = base64.b64decode(envelope["kdf"]["salt"], validate=True)
            nonce = base64.b64decode(envelope["nonce"], validate=True)
            ciphertext = base64.b64decode(envelope["ciphertext"], validate=True)
            if len(salt) != 16 or len(nonce) != 12 or not 16 < len(ciphertext) <= _MAX_MANIFEST_BYTES:
                raise ValueError("manifest bounds")
            wrapping_key = cls._derive(passphrase, salt)
            plaintext = AESGCM(wrapping_key).decrypt(
                nonce,
                ciphertext,
                cls._aad(envelope["run_id"], root, replica),
            )
            payload = json.loads(plaintext)
            instance = cls(
                path,
                root,
                replica,
                payload,
                salt,
                wrapping_key,
                directory_fd,
                lock_fd,
            )
            instance._validate_payload(
                cycles=cycles,
                tasks_per_cycle=tasks_per_cycle,
                run_id=envelope["run_id"],
            )
            return instance
        except Exception as exc:
            if lock_fd is not None:
                os.close(lock_fd)
            os.close(directory_fd)
            if isinstance(exc, (ValueError, QueueUnavailable)):
                if isinstance(exc, QueueUnavailable):
                    raise
            raise QueueUnavailable("benchmark key custody authentication failed") from exc

    def _validate_payload(self, *, cycles, tasks_per_cycle, run_id=None):
        p = self.payload
        required = {
            "schema",
            "run_id",
            "root",
            "replica",
            "cycles",
            "tasks_per_cycle",
            "seed",
            "replica_id",
            "keys",
            "phase",
            "created_at",
            "progress",
            "final",
        }
        if not isinstance(p, dict) or set(p) != required:
            raise QueueUnavailable("benchmark key payload schema mismatch")
        if (
            p["schema"] != _SCHEMA
            or (run_id is not None and p["run_id"] != run_id)
            or p["root"] != str(self.root)
            or p["replica"] != str(self.replica)
            or p["cycles"] != cycles
            or p["tasks_per_cycle"] != tasks_per_cycle
            or p["phase"] not in {"running", "paused", "finalizing", "complete"}
            or (p["phase"] in {"finalizing", "complete"} and not isinstance(p["final"], dict))
            or (p["phase"] in {"running", "paused"} and p["final"] is not None)
            or type(p["created_at"]) not in (int, float)
            or not math.isfinite(p["created_at"])
            or p["created_at"] < 0
        ):
            raise QueueUnavailable("benchmark key custody scope mismatch")
        if (
            not isinstance(p["run_id"], str)
            or len(p["run_id"]) != 32
            or any(c not in "0123456789abcdef" for c in p["run_id"])
            or not isinstance(p["seed"], str)
            or len(p["seed"]) != 32
            or any(c not in "0123456789abcdef" for c in p["seed"])
            or not isinstance(p["replica_id"], str)
            or not p["replica_id"].startswith("synthetic-")
            or not isinstance(p["keys"], dict)
            or set(p["keys"]) != _KEY_NAMES
            or any(
                not isinstance(v, str) or len(v) != 64 or any(c not in "0123456789abcdef" for c in v)
                for v in p["keys"].values()
            )
            or len(set(p["keys"].values())) != len(_KEY_NAMES)
        ):
            raise QueueUnavailable("benchmark key material invalid")
        progress = p["progress"]
        fields = {
            "cycle_reports",
            "elapsed_seconds",
            "active_started_at",
            "resume_count",
            "cursor",
            "archive_cursor",
            "retention_cursor",
            "copy_total",
            "retention_total",
        }
        if not isinstance(progress, dict) or set(progress) != fields:
            raise QueueUnavailable("benchmark resume checkpoint schema mismatch")
        numbers = ("elapsed_seconds", "copy_total", "retention_total")
        if (
            not isinstance(progress["cycle_reports"], list)
            or len(progress["cycle_reports"]) > cycles
            or type(progress["resume_count"]) is not int
            or progress["resume_count"] < 0
            or any(
                type(progress[k]) is not int or progress[k] < 0
                for k in ("cursor", "archive_cursor", "retention_cursor")
            )
            or any(
                type(progress[k]) not in (int, float) or not math.isfinite(progress[k]) or progress[k] < 0
                for k in numbers
            )
            or (
                progress["active_started_at"] is not None
                and (
                    type(progress["active_started_at"]) not in (int, float)
                    or not math.isfinite(progress["active_started_at"])
                    or progress["active_started_at"] < 0
                )
            )
        ):
            raise QueueUnavailable("benchmark resume checkpoint invalid")
        maximum = cycles * tasks_per_cycle * 3
        if (
            progress["cursor"] > maximum
            or progress["archive_cursor"] > progress["cursor"]
            or progress["retention_cursor"] > progress["archive_cursor"]
            or any(progress[name] % 3 for name in ("cursor", "archive_cursor", "retention_cursor"))
        ):
            raise QueueUnavailable("benchmark resume checkpoint exceeds run bounds")

    def key(self, name):
        if name not in _KEY_NAMES:
            raise KeyError(name)
        return bytes.fromhex(self.payload["keys"][name])

    def save(self, *, create=False):
        if self._directory_fd is None or self._lock_fd is None:
            raise QueueUnavailable("benchmark custody lease is closed")
        self._validate_payload(
            cycles=self.payload["cycles"],
            tasks_per_cycle=self.payload["tasks_per_cycle"],
            run_id=self.payload["run_id"],
        )
        nonce = secrets.token_bytes(12)
        plaintext = _canonical(self.payload).encode()
        ciphertext = AESGCM(self._wrapping_key).encrypt(
            nonce,
            plaintext,
            self._aad(self.payload["run_id"], self.root, self.replica),
        )
        envelope = {
            "schema": _SCHEMA,
            "run_id": self.payload["run_id"],
            "kdf": {
                "name": "pbkdf2-hmac-sha256",
                "iterations": _ITERATIONS,
                "salt": base64.b64encode(self._salt).decode("ascii"),
            },
            "aead": "AES-256-GCM",
            "nonce": base64.b64encode(nonce).decode("ascii"),
            "ciphertext": base64.b64encode(ciphertext).decode("ascii"),
        }
        _atomic_write(self._directory_fd, _canonical(envelope).encode() + b"\n", create=create)

    def close(self):
        lock_fd, self._lock_fd = self._lock_fd, None
        directory_fd, self._directory_fd = self._directory_fd, None
        for fd in (lock_fd, directory_fd):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def __del__(self):
        try:
            self.close()
        except BaseException:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
