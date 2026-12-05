"""Authenticated external freshness witness contract (qualification only).

The authority must maintain a non-rollbackable, linearizable CAS register.
No local file or signing key is provisioned by this client.
"""
import base64
import fcntl
import hashlib
import json
import os
import re
import secrets
import sqlite3
import ssl
import stat
import subprocess
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import RLock
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener
from uuid import uuid4

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from .tpm_tool_custody import TPMToolCustodyError, resolve_tpm_tool


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")


@dataclass(frozen=True)
class WitnessBinding:
    checkpoint_id: str
    epoch: int
    public_key: bytes
    authority: object
    require_tpm_anchor: bool = False

    def identity(self):
        if (type(self.require_tpm_anchor) is not bool
                or not isinstance(self.checkpoint_id, str)
                or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,256}", self.checkpoint_id)
                or type(self.epoch) is not int
                or not 0 < self.epoch < 2**63 or not isinstance(self.public_key, bytes)
                or len(self.public_key) != 32):
            raise ValueError("invalid witness binding")
        return {"checkpoint_id": self.checkpoint_id, "epoch": self.epoch,
                "key_sha256": hashlib.sha256(self.public_key).hexdigest(),
                "tpm_anchor": self.require_tpm_anchor}

    def _exchange(self, operation, identity_sha256, expected=None, proposed=None):
        challenge = secrets.token_hex(32)
        scope = self.identity()
        # The nonce is signed, including on an authenticated absence response.
        if operation == "read":
            body, signature = self.authority.read(scope, identity_sha256, challenge)
        else:
            body, signature = self.authority.compare_and_advance(
                scope, identity_sha256, expected, proposed, challenge)
        if not isinstance(body, dict) or set(body) != {
                "schema", "scope", "identity_sha256", "challenge", "head"}:
            raise ValueError("invalid witness envelope")
        if (body["schema"] != "graph-checkpoint-witness.v1"
                or body["scope"] != scope or body["identity_sha256"] != identity_sha256
                or body["challenge"] != challenge):
            raise ValueError("witness scope or freshness mismatch")
        Ed25519PublicKey.from_public_bytes(self.public_key).verify(signature, _canonical(body))
        head = body["head"]
        if head is not None:
            if (not isinstance(head, dict) or set(head) != {"sequence", "checksum"}
                    or type(head["sequence"]) is not int
                    or not 0 < head["sequence"] < 2**63
                    or not isinstance(head["checksum"], str) or len(head["checksum"]) != 64
                    or any(c not in "0123456789abcdef" for c in head["checksum"])):
                raise ValueError("invalid witness head")
        return head

    def read(self, identity_sha256):
        return self._exchange("read", identity_sha256)

    def read_attestation(self, identity_sha256):
        """Return a freshly challenged, cryptographically verified signed head."""
        if not isinstance(identity_sha256, str) or not _SHA.fullmatch(identity_sha256):
            raise ValueError("invalid witness identity digest")
        challenge = secrets.token_hex(32)
        scope = self.identity()
        body, signature = self.authority.read(scope, identity_sha256, challenge)
        if not isinstance(body, dict) or set(body) != {
                "schema", "scope", "identity_sha256", "challenge", "head"}:
            raise ValueError("invalid witness envelope")
        if (body["schema"] != "graph-checkpoint-witness.v1"
                or body["scope"] != scope
                or body["identity_sha256"] != identity_sha256
                or body["challenge"] != challenge
                or not isinstance(signature, bytes) or len(signature) != 64):
            raise ValueError("witness scope or freshness mismatch")
        Ed25519PublicKey.from_public_bytes(self.public_key).verify(
            signature, _canonical(body)
        )
        head = body["head"]
        if head is not None and (
                not isinstance(head, dict) or set(head) != {"sequence", "checksum"}
                or type(head["sequence"]) is not int
                or not 0 < head["sequence"] < 2**63
                or not isinstance(head["checksum"], str)
                or not _SHA.fullmatch(head["checksum"])):
            raise ValueError("invalid witness head")
        return body, signature

    def advance(self, identity_sha256, expected, proposed):
        if (not isinstance(proposed, dict) or set(proposed) != {"sequence", "checksum"}
                or type(proposed["sequence"]) is not int
                or not 0 < proposed["sequence"] < 2**63
                or not isinstance(proposed["checksum"], str) or not _SHA.fullmatch(proposed["checksum"])):
            raise ValueError("invalid witness advance proposal")
        if expected is not None:
            if (not isinstance(expected, dict) or set(expected) != {"sequence", "checksum"}
                    or type(expected["sequence"]) is not int
                    or not 0 < expected["sequence"] < 2**63
                    or not isinstance(expected["checksum"], str) or not _SHA.fullmatch(expected["checksum"])
                    or proposed["sequence"] != expected["sequence"] + 1):
                raise ValueError("non-contiguous witness advance")
        if self._exchange("advance", identity_sha256, expected, proposed) != proposed:
            raise ValueError("witness CAS did not acknowledge proposed head")


_SHA = re.compile(r"[0-9a-f]{64}")
_SQLITE_INTEGER_MAX = (1 << 63) - 1


class WitnessCounterError(RuntimeError):
    """The TPM monotonic counter could not prove one exact state transition."""


class TPM2ToolsNvCounter:
    """Fail-closed TPM 2.0 NV counter using tpm2-tools.

    The NV index must be operator-provisioned as an eight-byte TPM counter
    with ownerread/ownerwrite attributes. This class never defines, clears,
    undefines, or resets an NV index. TPM errors after increment are ambiguous;
    callers must reread the counter and reconcile a durable pending intent.
    """
    @staticmethod
    def _trusted_directory(path, *, label):
        """Require every path component to be trusted against replacement."""
        path = Path(path)
        if not path.is_absolute() or path.resolve(strict=True) != path:
            raise ValueError(f"{label} must be absolute and canonical")
        current = Path("/")
        trusted_owners = {0, os.geteuid()}
        for component in path.parts[1:]:
            current = current / component
            try:
                info = current.lstat()
            except OSError as exc:
                raise ValueError(f"{label} custody is unavailable") from exc
            writable = bool(info.st_mode & 0o022)
            sticky = bool(info.st_mode & stat.S_ISVTX)
            sticky_public_ancestor = writable and sticky
            if (
                not stat.S_ISDIR(info.st_mode)
                or (writable and not sticky)
                or (not sticky_public_ancestor and info.st_uid not in trusted_owners)
            ):
                raise ValueError(f"{label} custody is unsafe")
        return path.lstat()

    def __init__(self, index, *, lock_path, tcti="device:/dev/tpmrm0",
                 tpm2_nvread="tpm2_nvread", tpm2_nvincrement="tpm2_nvincrement",
                 owner_auth_file=None, index_auth_file=None, timeout=5, temp_dir=None):
        if type(index) is not int or not 0x01500000 <= index <= 0x015FFFFF:
            raise ValueError("TPM NV counter index must use the dedicated application range")
        if (not isinstance(tcti, str) or not 1 <= len(tcti) <= 512
                or any(c in tcti for c in "\x00\r\n")
                or type(timeout) not in (int, float) or not 0 < timeout <= 30):
            raise ValueError("invalid TPM NV counter configuration")
        self.index=index
        self.tcti=tcti
        self.timeout=float(timeout)
        self.lock_path=Path(lock_path)
        if not self.lock_path.is_absolute() or self.lock_path.is_symlink():
            raise ValueError("TPM counter lock path must be absolute and not a symlink")
        if self.lock_path.parent.resolve(strict=True) != self.lock_path.parent:
            raise ValueError("TPM counter lock parent must not contain symlinks")
        parent = self._trusted_directory(
            self.lock_path.parent, label="TPM counter lock parent"
        )
        if parent.st_uid != os.geteuid() or parent.st_mode & 0o077:
            raise ValueError("TPM counter lock parent must be private and owner-controlled")
        if owner_auth_file is not None and index_auth_file is not None:
            raise ValueError("choose owner or index authorization, not both")
        self.owner_auth_file=self._private_auth_file(owner_auth_file)
        self.index_auth_file=self._private_auth_file(index_auth_file)
        self.temp_dir=Path(temp_dir) if temp_dir is not None else None
        if self.temp_dir is not None:
            if not self.temp_dir.is_absolute() or self.temp_dir.is_symlink():
                raise ValueError("TPM counter temporary directory must be absolute and not a symlink")
            temp_st = self._trusted_directory(
                self.temp_dir, label="TPM counter temporary directory"
            )
            if temp_st.st_uid != os.geteuid() or temp_st.st_mode & 0o077:
                raise ValueError("TPM counter temporary directory must be private")
        self.nvread=self._executable(tpm2_nvread)
        self.nvincrement=self._executable(tpm2_nvincrement)

    @staticmethod
    def _executable(value):
        if not isinstance(value, str) or not value or "\x00" in value:
            raise ValueError("invalid TPM tool executable")
        try:
            return resolve_tpm_tool(value, label="TPM counter tool")
        except TPMToolCustodyError as exc:
            raise ValueError("TPM counter tool custody rejected") from exc

    @staticmethod
    def _private_auth_file(value):
        if value is None:
            return None
        path = Path(value)
        if (
            not path.is_absolute()
            or path == Path("/")
            or path.is_symlink()
            or path.parent.resolve(strict=True) != path.parent
        ):
            raise ValueError("TPM owner authorization path must be absolute and symlink-free")

        # The file can be mode 0600 and still be replaceable if a parent is
        # controlled by another account or is writable without the sticky bit.
        TPM2ToolsNvCounter._trusted_directory(
            path.parent, label="TPM owner authorization parent"
        )

        try:
            st = path.lstat()
        except OSError as exc:
            raise ValueError("TPM owner authorization file is unavailable") from exc
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_uid != os.geteuid()
            or st.st_mode & 0o077
            or st.st_nlink != 1
            or not 1 <= st.st_size <= 4096
        ):
            raise ValueError("TPM owner authorization file must be private and owner-controlled")
        return path

    def _environment(self):
        return {
            "PATH": os.defpath,
            "LANG": "C",
            "LC_ALL": "C",
            "TPM2TOOLS_TCTI": self.tcti,
        }

    def _run(self, executable, arguments):
        try:
            result = subprocess.run(
                [executable, *arguments], env=self._environment(),
                stdin=subprocess.DEVNULL, capture_output=True,
                timeout=self.timeout, check=False,
            )
        except (OSError,subprocess.TimeoutExpired) as exc:
            raise WitnessCounterError("TPM counter command unavailable or timed out") from exc
        if result.returncode != 0:
            raise WitnessCounterError(
                f"TPM counter command rejected (exit {result.returncode})"
            )

    def _auth_args(self):
        if self.index_auth_file is not None:
            # No -C: tpm2-tools authorizes with the NV index's own authValue.
            return ["-P", "file:" + str(self.index_auth_file)]
        if self.owner_auth_file is not None:
            return ["-C", "o", "-P", "file:" + str(self.owner_auth_file)]
        return ["-C", "o"]

    @contextmanager
    def _exclusive_lock(self):
        fd=None
        try:
            fd=os.open(self.lock_path,os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW|os.O_CLOEXEC|os.O_NONBLOCK,0o600)
            st=os.fstat(fd)
            if (not stat.S_ISREG(st.st_mode) or st.st_uid!=os.geteuid()
                    or st.st_mode & 0o077 or st.st_nlink!=1):
                raise WitnessCounterError("unsafe TPM counter lock file")
            fcntl.flock(fd,fcntl.LOCK_EX)
            yield
        except OSError as exc:
            raise WitnessCounterError("TPM counter lock unavailable") from exc
        finally:
            if fd is not None:
                os.close(fd)

    def read(self):
        try:
            with tempfile.TemporaryDirectory(prefix="assistx-tpm-counter-",
                    dir=str(self.temp_dir) if self.temp_dir is not None else None) as directory:
                output=Path(directory)/"counter.bin"
                self._run(self.nvread,[*self._auth_args(),"-s","8",
                    "-o",str(output),hex(self.index)])
                raw=output.read_bytes()
        except WitnessCounterError:
            raise
        except (OSError,ValueError) as exc:
            raise WitnessCounterError("TPM counter read failed") from exc
        if len(raw)!=8:
            raise WitnessCounterError("TPM counter returned an invalid width")
        return int.from_bytes(raw,"big",signed=False)

    def increment_if(self, expected):
        if type(expected) is not int or not 0 <= expected < 2**64-1:
            raise ValueError("invalid expected TPM counter value")
        with self._exclusive_lock():
            current=self.read()
            if current!=expected:
                raise WitnessCounterError("TPM counter compare failed")
            self._run(self.nvincrement,[*self._auth_args(),hex(self.index)])
            observed=self.read()
            if observed!=expected+1:
                raise WitnessCounterError("TPM counter increment outcome is ambiguous")
            return observed


@dataclass(frozen=True)
class BrokerRefusalVerifier:
    """Verify attempt-bound, signed proof that a broker did not forward a request."""
    broker_id: str
    epoch: int
    public_key: bytes
    max_validity_ms: int = 300_000

    def identity(self):
        if (not isinstance(self.broker_id, str) or not self.broker_id
                or len(self.broker_id) > 128 or type(self.epoch) is not int
                or self.epoch < 1 or not isinstance(self.public_key, bytes)
                or len(self.public_key) != 32 or type(self.max_validity_ms) is not int
                or not 1_000 <= self.max_validity_ms <= 900_000):
            raise ValueError("invalid broker refusal verifier")
        return {"broker_id": self.broker_id, "epoch": self.epoch,
                "key_sha256": hashlib.sha256(self.public_key).hexdigest(),
                "max_validity_ms": self.max_validity_ms}

    def verify(self, certificate, *, expected, now_ms=None):
        scope = self.identity()
        if (not isinstance(certificate, dict)
                or set(certificate) != {"body", "signature"}
                or not isinstance(certificate["body"], dict)
                or not isinstance(certificate["signature"], str)):
            raise ValueError("invalid broker refusal certificate envelope")
        body = certificate["body"]
        required = {"schema", "broker_id", "broker_epoch", "certificate_id",
                    "attempt_id", "request_sha256", "plan_sha256", "task_id",
                    "profile_id", "forwarded", "reason", "issued_at_ms",
                    "expires_at_ms"}
        if set(body) != required:
            raise ValueError("invalid broker refusal certificate fields")
        signature = base64.b64decode(certificate["signature"], validate=True)
        if len(signature) != 64:
            raise ValueError("invalid broker refusal signature length")
        Ed25519PublicKey.from_public_bytes(self.public_key).verify(signature, _canonical(body))
        if (body["schema"] != "broker-refusal.v1"
                or body["broker_id"] != scope["broker_id"]
                or type(body["broker_epoch"]) is not int or body["broker_epoch"] != scope["epoch"]
                or body["forwarded"] is not False
                or not isinstance(body["certificate_id"], str)
                or not re.fullmatch(r"[A-Za-z0-9_.:-]{16,256}", body["certificate_id"])
                or not isinstance(body["attempt_id"], str)
                or not re.fullmatch(r"[0-9a-f]{32}", body["attempt_id"])
                or not isinstance(body["request_sha256"], str) or not _SHA.fullmatch(body["request_sha256"])
                or not isinstance(body["plan_sha256"], str) or not _SHA.fullmatch(body["plan_sha256"])
                or not isinstance(body["task_id"], str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", body["task_id"])
                or not isinstance(body["profile_id"], str)
                or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", body["profile_id"])
                or not isinstance(body["reason"], str) or not 0 < len(body["reason"]) <= 128
                or type(body["issued_at_ms"]) is not int
                or not 0 < body["issued_at_ms"] < 2**63
                or type(body["expires_at_ms"]) is not int
                or not body["issued_at_ms"] < body["expires_at_ms"] < 2**63
                or body["expires_at_ms"] - body["issued_at_ms"] > self.max_validity_ms):
            raise ValueError("broker refusal certificate failed policy")
        if (not isinstance(expected, dict)
                or set(expected) != {"task_id", "plan_sha256", "profile_id",
                                     "attempt_id", "request_sha256"}):
            raise ValueError("broker refusal expected identity incomplete")
        for key, value in expected.items():
            if body.get(key) != value:
                raise ValueError("broker refusal certificate identity mismatch")
        if now_ms is not None and (type(now_ms) is not int
                or not body["issued_at_ms"] <= now_ms <= body["expires_at_ms"]):
            raise ValueError("broker refusal certificate expired or not yet valid")
        return body


class SQLiteWitnessAuthority:
    """Durable CAS witness authority for deployment on a separately protected host.

    This implementation provides durable SQLite state and a separately stored
    Ed25519 key. Independence depends on deploying its directory and key on a
    separately administered host/device; local use is qualification only.
    """
    DB_NAME = "graph-checkpoint-witness.sqlite3"
    WITNESS_SIGNING_MATERIAL_FILE = "graph-checkpoint-witness.ed25519"

    def __init__(self, directory, *, allow_tpm_guard=False):
        if type(allow_tpm_guard) is not bool:
            raise ValueError("invalid TPM guard access policy")
        self.root = Path(directory)
        self._lock = RLock()
        self.db_path = self.root / self.DB_NAME
        self.key_path = self.root / self.WITNESS_SIGNING_MATERIAL_FILE
        self._check_root()
        self._check_file(self.key_path)
        self._check_file(self.db_path)
        fd = os.open(self.key_path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            key_stat = os.fstat(fd)
            if (not stat.S_ISREG(key_stat.st_mode) or key_stat.st_uid != os.geteuid()
                    or key_stat.st_mode & 0o077 or key_stat.st_nlink != 1):
                raise ValueError("unsafe witness signing key")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                raw = stream.read(33)
        finally:
            os.close(fd)
        if len(raw) != 32:
            raise ValueError("witness signing key length invalid")
        self._private_key = Ed25519PrivateKey.from_private_bytes(raw)
        self._public_key = self._private_key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        self._check_database()
        db = self._connect()
        try:
            tables = {row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            guarded = {"witness_tpm_counter_state", "witness_tpm_counter_pending"} & tables
            if guarded and (not allow_tpm_guard or guarded != {
                    "witness_tpm_counter_state", "witness_tpm_counter_pending"}):
                raise ValueError(
                    "TPM counter guard requires TPMAnchoredSQLiteWitnessAuthority; downgrade refused"
                )
        finally:
            db.close()

    @classmethod
    def provision(cls, directory):
        root = Path(directory)
        if not root.is_absolute() or root.is_symlink():
            raise ValueError("witness directory must be absolute and not a symlink")
        if not root.exists():
            root.mkdir(mode=0o700, parents=True, exist_ok=False)
        st = root.lstat()
        if (not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid()
                or st.st_mode & 0o077 or root.resolve(strict=True) != root):
            raise ValueError("witness directory must be private and owner-controlled")
        key_path = root / cls.WITNESS_SIGNING_MATERIAL_FILE
        private = Ed25519PrivateKey.generate()
        raw = private.private_bytes(serialization.Encoding.Raw,
            serialization.PrivateFormat.Raw, serialization.NoEncryption())
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, "wb", closefd=True) as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
        except Exception:
            raise
        db_path = root / cls.DB_NAME
        fd = os.open(db_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        db = sqlite3.connect(db_path)
        try:
            db.execute("PRAGMA journal_mode=DELETE")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("""CREATE TABLE witness_heads (
                checkpoint_id TEXT NOT NULL,
                epoch INTEGER NOT NULL,
                identity_sha256 TEXT NOT NULL,
                sequence INTEGER NOT NULL,
                checksum TEXT NOT NULL,
                PRIMARY KEY(checkpoint_id, epoch, identity_sha256)
            )""")
            db.execute("""CREATE TABLE witness_scopes (
                checkpoint_id TEXT PRIMARY KEY,
                epoch INTEGER NOT NULL,
                identity_sha256 TEXT NOT NULL,
                key_sha256 TEXT NOT NULL,
                registered_at_ms INTEGER NOT NULL
            )""")
            db.execute("""CREATE TRIGGER witness_scopes_no_update
                BEFORE UPDATE ON witness_scopes
                BEGIN SELECT RAISE(ABORT,'immutable witness scope'); END""")
            db.execute("""CREATE TRIGGER witness_scopes_no_delete
                BEFORE DELETE ON witness_scopes
                BEGIN SELECT RAISE(ABORT,'immutable witness scope'); END""")
            db.commit()
        finally:
            db.close()
        dfd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
        return cls(root)

    @property
    def public_key(self):
        return self._public_key

    def _check_root(self):
        st = self.root.lstat()
        if (not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid()
                or st.st_mode & 0o077 or self.root.resolve(strict=True) != self.root):
            raise ValueError("unsafe witness authority directory")

    def _check_file(self, path):
        st = path.lstat()
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid()
                or st.st_mode & 0o077 or st.st_nlink != 1):
            raise ValueError("unsafe witness authority file")

    def _connect(self):
        self._check_root()
        self._check_file(self.db_path)
        for suffix in ("-journal", "-wal", "-shm"):
            sidecar = Path(str(self.db_path) + suffix)
            try:
                st = sidecar.lstat()
            except FileNotFoundError:
                continue
            if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid()
                    or st.st_mode & 0o077 or st.st_nlink != 1):
                raise ValueError("unsafe witness authority sidecar")
        db = sqlite3.connect("file:" + quote(str(self.db_path), safe="/") + "?mode=rw",
                             uri=True, timeout=10, isolation_level=None)
        db.execute("PRAGMA synchronous=FULL")
        db.execute("PRAGMA busy_timeout=10000")
        if (db.execute("PRAGMA synchronous").fetchone() != (2,)
                or db.execute("PRAGMA journal_mode").fetchone() != ("delete",)):
            db.close()
            raise ValueError("witness authority durability mode unavailable")
        return db

    def _check_database(self):
        for suffix in ("-journal", "-wal", "-shm"):
            sidecar = Path(str(self.db_path) + suffix)
            try:
                st = sidecar.lstat()
            except FileNotFoundError:
                continue
            if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid()
                    or st.st_mode & 0o077 or st.st_nlink != 1):
                raise ValueError("unsafe witness authority sidecar")
        db = self._connect()
        try:
            columns = db.execute("PRAGMA table_info(witness_heads)").fetchall()
            if ([row[1] for row in columns] != [
                    "checkpoint_id", "epoch", "identity_sha256", "sequence", "checksum"]
                    or [row[5] for row in columns] != [1, 2, 3, 0, 0]):
                raise ValueError("witness authority schema mismatch")
            scope_columns = db.execute("PRAGMA table_info(witness_scopes)").fetchall()
            if ([row[1] for row in scope_columns] != [
                    "checkpoint_id", "epoch", "identity_sha256", "key_sha256", "registered_at_ms"]
                    or [row[5] for row in scope_columns] != [1, 0, 0, 0, 0]):
                raise ValueError("witness scope registry schema mismatch")
            triggers = {row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger'")}
            if not {"witness_scopes_no_update", "witness_scopes_no_delete"} <= triggers:
                raise ValueError("witness scope registry immutability triggers missing")
            if db.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                raise ValueError("witness authority database integrity failure")
        finally:
            db.close()

    def _scope(self, scope, identity_sha256):
        if isinstance(scope,dict) and scope.get("tpm_anchor") is True:
            raise ValueError("TPM hardware anchor is required")
        if (not isinstance(scope, dict)
                or set(scope) not in (
                    {"checkpoint_id", "epoch", "key_sha256"},
                    {"checkpoint_id", "epoch", "key_sha256", "tpm_anchor"})
                or type(scope.get("tpm_anchor",False)) is not bool
                or scope.get("tpm_anchor",False) is not False
                or not isinstance(scope["checkpoint_id"], str)
                or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,256}", scope["checkpoint_id"])
                or type(scope["epoch"]) is not int or not 0 < scope["epoch"] < 2**63
                or scope["key_sha256"] != hashlib.sha256(self._public_key).hexdigest()
                or not isinstance(identity_sha256, str) or not _SHA.fullmatch(identity_sha256)):
            raise ValueError("witness scope rejected")
        return scope["checkpoint_id"], scope["epoch"], identity_sha256

    def _response(self, scope, identity_sha256, challenge, head):
        body = {"schema": "graph-checkpoint-witness.v1", "scope": scope,
                "identity_sha256": identity_sha256, "challenge": challenge,
                "head": head}
        return body, self._private_key.sign(_canonical(body))

    def register_scope(self, checkpoint_id, epoch, identity_sha256):
        """Locally provision one immutable scope; deliberately absent from HTTP API."""
        key_sha256 = hashlib.sha256(self._public_key).hexdigest()
        scope = {"checkpoint_id": checkpoint_id, "epoch": epoch,
                 "key_sha256": key_sha256}
        self._scope(scope, identity_sha256)
        with self._lock:
            db = self._connect()
            try:
                db.execute("BEGIN IMMEDIATE")
                existing = db.execute("""SELECT epoch,identity_sha256,key_sha256
                    FROM witness_scopes WHERE checkpoint_id=?""", (checkpoint_id,)).fetchone()
                expected = (epoch, identity_sha256, key_sha256)
                if existing is None:
                    db.execute("""INSERT INTO witness_scopes
                        (checkpoint_id,epoch,identity_sha256,key_sha256,registered_at_ms)
                        VALUES(?,?,?,?,?)""",
                        (checkpoint_id, epoch, identity_sha256, key_sha256,
                         int(time.time()*1000)))
                    outcome = "registered"
                elif existing == expected:
                    outcome = "already_registered"
                else:
                    raise ValueError("checkpoint witness scope already pinned differently")
                db.commit()
                return outcome
            except Exception:
                db.rollback()
                raise
            finally:
                db.close()

    def _require_registered_scope(self, db, key):
        row = db.execute("""SELECT epoch,identity_sha256,key_sha256
            FROM witness_scopes WHERE checkpoint_id=?""", (key[0],)).fetchone()
        expected = (key[1], key[2], hashlib.sha256(self._public_key).hexdigest())
        if row != expected:
            raise ValueError("checkpoint witness scope not operator-provisioned")

    def read(self, scope, identity_sha256, challenge):
        key = self._scope(scope, identity_sha256)
        if not isinstance(challenge, str) or not re.fullmatch(r"[0-9a-f]{64}", challenge):
            raise ValueError("invalid witness challenge")
        with self._lock:
            db = self._connect()
            try:
                db.execute("BEGIN")
                self._require_registered_scope(db, key)
                row = db.execute("""SELECT sequence,checksum FROM witness_heads
                    WHERE checkpoint_id=? AND epoch=? AND identity_sha256=?""", key).fetchone()
                db.commit()
            finally:
                db.close()
        head = None if row is None else {"sequence": row[0], "checksum": row[1]}
        return self._response(scope, identity_sha256, challenge, head)

    def compare_and_advance(self, scope, identity_sha256, expected, proposed, challenge):
        key = self._scope(scope, identity_sha256)
        if (not isinstance(challenge, str) or not re.fullmatch(r"[0-9a-f]{64}", challenge)
                or not isinstance(proposed, dict) or set(proposed) != {"sequence", "checksum"}
                or type(proposed["sequence"]) is not int
                or not 0 < proposed["sequence"] < 2**63
                or not isinstance(proposed["checksum"], str) or not _SHA.fullmatch(proposed["checksum"])):
            raise ValueError("invalid witness CAS proposal")
        with self._lock:
            db = self._connect()
            try:
                db.execute("BEGIN IMMEDIATE")
                self._require_registered_scope(db, key)
                row = db.execute("""SELECT sequence,checksum FROM witness_heads
                    WHERE checkpoint_id=? AND epoch=? AND identity_sha256=?""", key).fetchone()
                current = None if row is None else {"sequence": row[0], "checksum": row[1]}
                if current != expected:
                    raise ValueError("witness CAS expected head mismatch")
                if current is not None and proposed["sequence"] <= current["sequence"]:
                    raise ValueError("witness sequence regression")
                if current is not None and proposed["sequence"] != current["sequence"] + 1:
                    raise ValueError("witness sequence gap")
                if current is None:
                    db.execute("""INSERT INTO witness_heads VALUES(?,?,?,?,?)""",
                        (*key, proposed["sequence"], proposed["checksum"]))
                else:
                    changed = db.execute("""UPDATE witness_heads SET sequence=?,checksum=?
                        WHERE checkpoint_id=? AND epoch=? AND identity_sha256=?
                        AND sequence=? AND checksum=?""",
                        (proposed["sequence"], proposed["checksum"], *key,
                         current["sequence"], current["checksum"])).rowcount
                    if changed != 1:
                        raise ValueError("witness CAS lost race")
                db.commit()
            except Exception:
                db.rollback()
                raise
            finally:
                db.close()
        return self._response(scope, identity_sha256, challenge, proposed)


class TPMAnchoredSQLiteWitnessAuthority:
    """SQLite witness whose global commit count is fenced by a TPM NV counter.

    A durable, signed pending intent is committed before NV_Increment. Recovery
    completes that exact intent if the counter is still old or already advanced
    by one. Any other counter/database relationship is a hard rollback HOLD.
    The TPM index must be exclusive to this authority and pre-provisioned.
    """
    STATE_TABLE="witness_tpm_counter_state"
    PENDING_TABLE="witness_tpm_counter_pending"

    def __init__(self, authority, counter, *, counter_baseline=None):
        if (not isinstance(authority, SQLiteWitnessAuthority)
                or not callable(getattr(counter, "read", None))
                or not callable(getattr(counter, "increment_if", None))):
            raise ValueError("invalid TPM-anchored witness dependencies")
        self.authority=authority
        self.counter=counter
        self.root=authority.root
        self.db_path=authority.db_path
        self._lock=authority._lock
        self._private_key=authority._private_key
        self._public_key=authority.public_key
        self.lock_path=self.root/"graph-witness-tpm-anchor.lock"
        self._initialize_guard(counter_baseline)

    @classmethod
    def provision(cls,directory,counter,*,counter_baseline):
        authority=SQLiteWitnessAuthority.provision(directory)
        return cls(authority,counter,counter_baseline=counter_baseline)

    @property
    def public_key(self):
        return self._public_key

    @contextmanager
    def _exclusive_lock(self):
        fd=None
        try:
            fd=os.open(self.lock_path,os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW|os.O_CLOEXEC|os.O_NONBLOCK,0o600)
            st=os.fstat(fd)
            if (not stat.S_ISREG(st.st_mode) or st.st_uid!=os.geteuid()
                    or st.st_mode&0o077 or st.st_nlink!=1):
                raise ValueError("unsafe TPM witness anchor lock")
            fcntl.flock(fd,fcntl.LOCK_EX)
            yield
        except OSError as exc:
            raise ValueError("TPM witness anchor lock unavailable") from exc
        finally:
            if fd is not None:
                os.close(fd)

    def _scope(self,scope,identity_sha256):
        if (not isinstance(scope,dict) or scope.get("tpm_anchor") is not True
                or set(scope)!={"checkpoint_id","epoch","key_sha256","tpm_anchor"}):
            raise ValueError("TPM hardware anchor is required")
        base_scope={key:value for key,value in scope.items() if key!="tpm_anchor"}
        return self.authority._scope(base_scope,identity_sha256)

    def _initialize_guard(self,counter_baseline):
        with self._exclusive_lock():
            db=self.authority._connect()
            try:
                tables={row[0] for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}
                required={self.STATE_TABLE,self.PENDING_TABLE}
                if not required<=tables:
                    if required & tables:
                        raise ValueError("partial TPM witness guard schema")
                    scopes=db.execute("SELECT COUNT(*) FROM witness_scopes").fetchone()[0]
                    heads=db.execute("SELECT COUNT(*) FROM witness_heads").fetchone()[0]
                    if scopes or heads:
                        raise ValueError("cannot attach TPM rollback guard to an existing witness history")
                    if (type(counter_baseline) is not int
                            or not 0 <= counter_baseline <= _SQLITE_INTEGER_MAX):
                        raise ValueError(
                            "fresh TPM witness counter baseline outside SQLite INTEGER range"
                        )
                    observed=self._counter_read()
                    if observed!=counter_baseline:
                        raise ValueError("TPM counter baseline does not match hardware")
                    db.execute("BEGIN IMMEDIATE")
                    db.execute(
                        f"CREATE TABLE {self.STATE_TABLE} ("
                        "singleton INTEGER PRIMARY KEY CHECK(singleton=1), "
                        "counter_value INTEGER NOT NULL CHECK(counter_value>=0))"
                    )
                    db.execute(
                        f"CREATE TABLE {self.PENDING_TABLE} ("
                        "singleton INTEGER PRIMARY KEY CHECK(singleton=1), "
                        "payload BLOB NOT NULL, signature BLOB NOT NULL)"
                    )
                    db.execute(f"INSERT INTO {self.STATE_TABLE} VALUES(1,?)",(counter_baseline,))
                    db.commit()
                else:
                    if counter_baseline is not None:
                        raise ValueError("counter baseline may only be supplied when first anchoring a fresh witness")
                    db.execute("BEGIN IMMEDIATE")
                    self._recover(db)
                    db.commit()
            except Exception:
                if db.in_transaction:
                    db.rollback()
                raise
            finally:
                db.close()

    def _verify_guard_schema(self,db):
        state=db.execute(f"PRAGMA table_info({self.STATE_TABLE})").fetchall()
        pending=db.execute(f"PRAGMA table_info({self.PENDING_TABLE})").fetchall()
        state_shape=[
            (row[1],str(row[2]).upper(),row[3],row[4],row[5]) for row in state
        ]
        pending_shape=[
            (row[1],str(row[2]).upper(),row[3],row[4],row[5]) for row in pending
        ]
        if (state_shape != [
                ("singleton","INTEGER",0,None,1),
                ("counter_value","INTEGER",1,None,0),
        ] or pending_shape != [
                ("singleton","INTEGER",0,None,1),
                ("payload","BLOB",1,None,0),
                ("signature","BLOB",1,None,0),
        ]):
            raise ValueError("TPM witness guard schema mismatch")
        state_rows=db.execute(
            f"SELECT singleton,counter_value FROM {self.STATE_TABLE}"
        ).fetchall()
        if len(state_rows)!=1 or state_rows[0][0]!=1:
            raise ValueError(
                "TPM witness counter state row cardinality or singleton invalid"
            )
        pending_rows=db.execute(
            f"SELECT singleton FROM {self.PENDING_TABLE}"
        ).fetchall()
        if len(pending_rows)>1 or any(row[0]!=1 for row in pending_rows):
            raise ValueError("TPM witness pending intent row cardinality or singleton invalid")

    def _counter_read(self):
        try:
            value=self.counter.read()
        except Exception as exc:
            raise ValueError("TPM monotonic counter unavailable") from exc
        if type(value) is not int or not 0 <= value <= _SQLITE_INTEGER_MAX:
            raise ValueError(
                "TPM monotonic counter returned value outside SQLite INTEGER range"
            )
        return value

    @staticmethod
    def _head_from_row(row):
        return None if row is None else {"sequence":row[0],"checksum":row[1]}

    def _recover(self,db):
        self._verify_guard_schema(db)
        state_row=db.execute(
            f"SELECT counter_value FROM {self.STATE_TABLE} WHERE singleton=1"
        ).fetchone()
        if state_row is None:
            raise ValueError("TPM witness counter state missing")
        old_counter=state_row[0]
        if (type(old_counter) is not int
                or not 0 <= old_counter <= _SQLITE_INTEGER_MAX):
            raise ValueError("TPM witness counter state outside SQLite INTEGER range")
        pending=db.execute(
            f"SELECT payload,signature FROM {self.PENDING_TABLE} WHERE singleton=1"
        ).fetchone()
        actual=self._counter_read()
        if pending is None:
            if actual!=old_counter:
                raise ValueError("TPM counter/database mismatch: rollback or unrecorded increment")
            return
        raw,signature=pending
        try:
            payload=json.loads(bytes(raw))
            if _canonical(payload)!=bytes(raw):
                raise ValueError("noncanonical TPM pending intent")
            Ed25519PublicKey.from_public_bytes(self._public_key).verify(bytes(signature),bytes(raw))
        except Exception as exc:
            raise ValueError("TPM pending intent signature invalid") from exc
        fields={"schema","old_counter","new_counter","checkpoint_id","epoch",
            "identity_sha256","expected","proposed"}
        if (not isinstance(payload,dict) or set(payload)!=fields
                or payload["schema"]!="graph-checkpoint-tpm-pending.v1"
                or type(payload["old_counter"]) is not int or payload["old_counter"]!=old_counter
                or old_counter >= _SQLITE_INTEGER_MAX
                or type(payload["new_counter"]) is not int or payload["new_counter"]!=old_counter+1
                or not isinstance(payload["checkpoint_id"],str)
                or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,256}",payload["checkpoint_id"])
                or type(payload["epoch"]) is not int or not 0<payload["epoch"]<2**63
                or not isinstance(payload["identity_sha256"],str) or not _SHA.fullmatch(payload["identity_sha256"])):
            raise ValueError("TPM pending intent policy rejected")
        expected=payload["expected"]
        proposed=payload["proposed"]
        if expected is not None and (not isinstance(expected,dict)
                or set(expected)!={"sequence","checksum"}
                or type(expected["sequence"]) is not int
                or not 0 < expected["sequence"] < 2**63
                or not isinstance(expected["checksum"],str) or not _SHA.fullmatch(expected["checksum"])):
            raise ValueError("TPM pending expected head invalid")
        if (not isinstance(proposed,dict) or set(proposed)!={"sequence","checksum"}
                or type(proposed["sequence"]) is not int
                or not 0 < proposed["sequence"] < 2**63
                or not isinstance(proposed["checksum"],str) or not _SHA.fullmatch(proposed["checksum"])
                or proposed["sequence"]!=(1 if expected is None else expected["sequence"]+1)):
            raise ValueError("TPM pending proposed head invalid")
        key=(payload["checkpoint_id"],payload["epoch"],payload["identity_sha256"])
        row = db.execute(
            "SELECT sequence,checksum FROM witness_heads "
            "WHERE checkpoint_id=? AND epoch=? AND identity_sha256=?",
            key,
        ).fetchone()
        if self._head_from_row(row)!=expected:
            raise ValueError("TPM pending intent no longer matches witness head")
        if actual==old_counter:
            try:
                self.counter.increment_if(old_counter)
            except Exception as exc:
                raise ValueError("TPM pending increment outcome unresolved") from exc
            # Do not trust the counter adapter's return value as proof of the
            # hardware state. Read the monotonic counter independently before
            # allowing the pending SQLite head to become visible.
            actual=self._counter_read()
        if actual!=old_counter+1:
            raise ValueError(
                "TPM counter does not match the pending intent's old or next value"
            )
        if expected is None:
            db.execute("INSERT INTO witness_heads VALUES(?,?,?,?,?)",
                (*key,proposed["sequence"],proposed["checksum"]))
        else:
            changed = db.execute(
                "UPDATE witness_heads SET sequence=?,checksum=? "
                "WHERE checkpoint_id=? AND epoch=? AND identity_sha256=? "
                "AND sequence=? AND checksum=?",
                (proposed["sequence"], proposed["checksum"], *key,
                 expected["sequence"], expected["checksum"]),
            ).rowcount
            if changed!=1:
                raise ValueError("TPM pending witness head update lost")
        db.execute(f"UPDATE {self.STATE_TABLE} SET counter_value=? WHERE singleton=1",(actual,))
        db.execute(f"DELETE FROM {self.PENDING_TABLE} WHERE singleton=1")

    def register_scope(self,checkpoint_id,epoch,identity_sha256):
        with self._exclusive_lock():
            db=self.authority._connect()
            try:
                db.execute("BEGIN IMMEDIATE")
                self._recover(db)
                db.commit()
            except Exception:
                if db.in_transaction:
                    db.rollback()
                raise
            finally:
                db.close()
            return self.authority.register_scope(checkpoint_id,epoch,identity_sha256)

    def read(self,scope,identity_sha256,challenge):
        key=self._scope(scope,identity_sha256)
        if not isinstance(challenge,str) or not re.fullmatch(r"[0-9a-f]{64}",challenge):
            raise ValueError("invalid witness challenge")
        with self._exclusive_lock():
            db=self.authority._connect()
            try:
                db.execute("BEGIN IMMEDIATE")
                self._recover(db)
                self.authority._require_registered_scope(db,key)
                row = db.execute(
            "SELECT sequence,checksum FROM witness_heads "
            "WHERE checkpoint_id=? AND epoch=? AND identity_sha256=?",
            key,
        ).fetchone()
                db.commit()
            except Exception:
                if db.in_transaction:
                    db.rollback()
                raise
            finally:
                db.close()
        return self.authority._response(
            scope, identity_sha256, challenge, self._head_from_row(row)
        )

    def compare_and_advance(self,scope,identity_sha256,expected,proposed,challenge):
        key=self._scope(scope,identity_sha256)
        if (not isinstance(challenge,str) or not re.fullmatch(r"[0-9a-f]{64}",challenge)
                or not isinstance(proposed,dict) or set(proposed)!={"sequence","checksum"}
                or type(proposed["sequence"]) is not int or not 0<proposed["sequence"]<2**63
                or not isinstance(proposed["checksum"],str) or not _SHA.fullmatch(proposed["checksum"])):
            raise ValueError("invalid TPM witness CAS proposal")
        if expected is not None and (not isinstance(expected,dict)
                or set(expected)!={"sequence","checksum"}
                or type(expected["sequence"]) is not int or not 0<expected["sequence"]<2**63
                or not isinstance(expected["checksum"],str) or not _SHA.fullmatch(expected["checksum"])):
            raise ValueError("invalid TPM witness expected head")
        with self._exclusive_lock():
            db=self.authority._connect()
            try:
                db.execute("BEGIN IMMEDIATE")
                self._recover(db)
                self.authority._require_registered_scope(db,key)
                row = db.execute(
            "SELECT sequence,checksum FROM witness_heads "
            "WHERE checkpoint_id=? AND epoch=? AND identity_sha256=?",
            key,
        ).fetchone()
                current=self._head_from_row(row)
                if current!=expected:
                    raise ValueError("witness CAS expected head mismatch")
                if proposed["sequence"]!=(1 if current is None else current["sequence"]+1):
                    raise ValueError("witness CAS sequence is not contiguous")
                old_counter=db.execute(f"SELECT counter_value FROM {self.STATE_TABLE} WHERE singleton=1").fetchone()[0]
                if old_counter >= _SQLITE_INTEGER_MAX:
                    raise ValueError("TPM monotonic counter exhausted SQLite INTEGER range")
                payload={"schema":"graph-checkpoint-tpm-pending.v1","old_counter":old_counter,
                    "new_counter":old_counter+1,"checkpoint_id":key[0],"epoch":key[1],
                    "identity_sha256":key[2],"expected":expected,"proposed":proposed}
                raw=_canonical(payload)
                signature=self._private_key.sign(raw)
                db.execute(f"INSERT INTO {self.PENDING_TABLE} VALUES(1,?,?)",(raw,signature))
                db.commit()
            except Exception:
                if db.in_transaction:
                    db.rollback()
                raise
            finally:
                db.close()
            try:
                self.counter.increment_if(old_counter)
            except Exception as exc:
                # Keep the signed pending intent. A subsequent read can inspect
                # the hardware counter and either finish or safely retry it.
                raise ValueError("TPM witness increment unresolved; pending intent retained") from exc
            db=self.authority._connect()
            try:
                db.execute("BEGIN IMMEDIATE")
                self._recover(db)
                row = db.execute(
            "SELECT sequence,checksum FROM witness_heads "
            "WHERE checkpoint_id=? AND epoch=? AND identity_sha256=?",
            key,
        ).fetchone()
                current=self._head_from_row(row)
                if current!=proposed:
                    raise ValueError("TPM witness commit readback mismatch")
                db.commit()
            except Exception:
                if db.in_transaction:
                    db.rollback()
                raise
            finally:
                db.close()
        return self.authority._response(
            scope, identity_sha256, challenge, proposed
        )

    def __getattr__(self,name):
        return getattr(self.authority,name)



class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class HTTPSWitnessAuthority:
    """mTLS client for a separately hosted SQLiteWitnessAuthority service."""
    def __init__(self, base_url, *, ca_file, client_cert, client_key, timeout=5):
        parsed = urlsplit(base_url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username
                or parsed.password or parsed.query or parsed.fragment
                or parsed.path not in ("", "/") or type(timeout) not in (int, float)
                or not 0 < timeout <= 30):
            raise ValueError("witness service must be an HTTPS origin with bounded timeout")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        context = ssl.create_default_context(cafile=str(ca_file))
        context.check_hostname = True
        context.verify_mode = ssl.CERT_REQUIRED
        context.load_cert_chain(certfile=str(client_cert), keyfile=str(client_key))
        self._opener = build_opener(HTTPSHandler(context=context), _NoRedirect())

    def _post(self, path, payload):
        url = self.base_url + path
        request = Request(url, data=_canonical(payload),
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST")
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                if response.geturl() != url or response.status != 200:
                    raise ValueError("witness service returned unexpected response")
                raw = response.read(64 * 1024 + 1)
        except HTTPError as exc:
            raise ValueError("witness service rejected request") from exc
        if len(raw) > 64 * 1024:
            raise ValueError("witness service response too large")
        result = json.loads(raw)
        if (not isinstance(result, dict) or set(result) != {"body", "signature"}
                or not isinstance(result["body"], dict)
                or not isinstance(result["signature"], str)):
            raise ValueError("invalid witness service response")
        return result["body"], base64.b64decode(result["signature"], validate=True)

    def read(self, scope, identity_sha256, challenge):
        return self._post("/v1/read", {"scope": scope,
            "identity_sha256": identity_sha256, "challenge": challenge})

    def compare_and_advance(self, scope, identity_sha256, expected, proposed, challenge):
        return self._post("/v1/advance", {"scope": scope,
            "identity_sha256": identity_sha256, "expected": expected,
            "proposed": proposed, "challenge": challenge})



def issue_broker_refusal_certificate(private_key, *, broker_id, broker_epoch,
        attempt_id, request_sha256, plan_sha256, task_id, profile_id,
        reason, issued_at_ms, validity_ms=30_000):
    """Create a signed no-forward certificate from the exclusive broker boundary."""
    if (not callable(getattr(private_key, "sign", None))
            or not isinstance(broker_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", broker_id)
            or type(broker_epoch) is not int or not 0 < broker_epoch < 2**63
            or not isinstance(attempt_id, str) or not re.fullmatch(r"[0-9a-f]{32}", attempt_id)
            or not isinstance(request_sha256, str) or not _SHA.fullmatch(request_sha256)
            or not isinstance(plan_sha256, str) or not _SHA.fullmatch(plan_sha256)
            or not isinstance(task_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", task_id)
            or not isinstance(profile_id, str) or not profile_id or len(profile_id) > 128
            or not isinstance(reason, str) or not 0 < len(reason) <= 128
            or type(issued_at_ms) is not int or issued_at_ms <= 0
            or type(validity_ms) is not int or not 1_000 <= validity_ms <= 900_000):
        raise ValueError("invalid broker refusal certificate input")
    body = {"schema": "broker-refusal.v1", "broker_id": broker_id,
        "broker_epoch": broker_epoch, "certificate_id": uuid4().hex,
        "attempt_id": attempt_id, "request_sha256": request_sha256,
        "plan_sha256": plan_sha256, "task_id": task_id,
        "profile_id": profile_id, "forwarded": False, "reason": reason,
        "issued_at_ms": issued_at_ms, "expires_at_ms": issued_at_ms + validity_ms}
    return {"body": body,
        "signature": base64.b64encode(private_key.sign(_canonical(body))).decode("ascii")}



def load_broker_refusal_signing_key(path):
    """Load an Ed25519 broker key only from a private, owner-controlled file."""
    key_path = Path(path)
    parent = key_path.parent
    if not key_path.is_absolute() or key_path.is_symlink():
        raise ValueError("broker refusal key path must be absolute and not a symlink")
    try:
        parent_st = parent.lstat()
    except OSError as exc:
        raise ValueError("broker refusal key directory unavailable") from exc
    if (not stat.S_ISDIR(parent_st.st_mode) or parent_st.st_uid != os.geteuid()
            or parent_st.st_mode & 0o077 or parent.resolve(strict=True) != parent):
        raise ValueError("broker refusal key directory must be private and owner-controlled")
    fd = os.open(key_path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid()
                or st.st_mode & 0o077 or st.st_nlink != 1):
            raise ValueError("unsafe broker refusal signing key")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(33)
    finally:
        os.close(fd)
    if len(raw) != 32:
        raise ValueError("broker refusal signing key length invalid")
    return Ed25519PrivateKey.from_private_bytes(raw)
