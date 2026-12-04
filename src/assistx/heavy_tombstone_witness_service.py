"""Reference witness-side verifier and durable monotonic CAS engine.

This is a service-side acceptance engine, not a claim that an independent
administrator has been provisioned. Its roots, signing key, database, and
authorization callbacks must be owned by a custodian outside the fleet
operator's administrative domain before production use. The SQLite history
is still rollbackable by an administrator who can restore the whole state
directory; production anti-rollback requires a separately administered
monotonic anchor (for example, a TPM NV counter or remote witness).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import sqlite3
import stat
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from .heavy_archive_custody import open_custodied_inbox_identity, open_custodied_reader
from .heavy_cold_tombstone_replica import (
    _load_receipt,
    restore_cold_replica,
    verify_cold_replica,
)
from .heavy_task_queue import QueueUnavailable
from .heavy_tombstone_continuity import (
    verify_inbox_archive_projection,
    verify_inbox_replica_handoff_from_custody,
)
from .heavy_tombstone_witness import (
    PinnedWitnessKey,
    VerifiedWitnessReceipt,
    _canonical,
    _validate_payload,
    _validate_successor,
    verify_signed_receipt,
)

_HEX = re.compile(r"[0-9a-f]{64}\Z")
_REPLICA_ID = re.compile(r"[0-9a-f]{32}\Z")
_KEY_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_RECEIPT_SCHEMA = "heavy-tombstone-witness-receipt.v1"


def _private_directory(path: Path, *, label: str) -> Path:
    path = Path(path)
    if not path.is_absolute():
        raise ValueError(f"{label} must be an absolute path")
    try:
        info = path.lstat()
    except OSError as exc:
        raise QueueUnavailable(f"{label} unavailable") from exc
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o077
    ):
        raise QueueUnavailable(f"{label} custody invalid")
    return path


def _read_private_signing_key(path: Path) -> Ed25519PrivateKey:
    path = Path(path)
    if not path.is_absolute():
        raise ValueError("witness signing key path must be absolute")
    fd = None
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | os.O_NONBLOCK)
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
            or info.st_nlink != 1
            or info.st_size != 32
        ):
            raise QueueUnavailable("witness signing key custody invalid")
        raw = os.read(fd, 33)
        if len(raw) != 32:
            raise QueueUnavailable("witness signing key size invalid")
        return Ed25519PrivateKey.from_private_bytes(raw)
    except OSError as exc:
        raise QueueUnavailable("witness signing key unavailable") from exc
    except ValueError as exc:
        raise QueueUnavailable("witness signing key invalid") from exc
    finally:
        if fd is not None:
            os.close(fd)


def _ensure_new_database(path: Path, state_root: Path) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        try:
            fd = os.open(
                path,
                os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
        except OSError as exc:
            raise QueueUnavailable("witness database cannot be created") from exc
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        directory_fd = os.open(state_root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        return
    except OSError as exc:
        raise QueueUnavailable("witness database cannot be inspected") from exc
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o077
        or info.st_nlink != 1
    ):
        raise QueueUnavailable("witness database custody invalid")


class SQLiteInboxCheckpointWitness:
    """Witness-side verifier plus FULL-synchronous monotonic receipt CAS.

    The configured roots and callbacks are witness-owned. A client supplies
    only the candidate payload and an untrusted replica-id locator. The
    witness verifies the receipt digest at that locator, restores the actual
    replica, re-derives the inbox projection from its separately custodied
    archive and inbox identity, verifies exact predecessor continuity, and
    only then signs and commits the successor.

    This class deliberately has no client-side genesis path. Genesis requires
    the configured out-of-band custodian authorization callback.
    """

    def __init__(
        self,
        *,
        state_root: Path,
        signing_key_root: Path,
        signing_key_path: Path,
        pinned_key: PinnedWitnessKey,
        namespace: str,
        inbox_binding: str,
        key_epoch: str,
        archive_root: Path,
        archive_custody_root: Path,
        archive_anchor_sha256: str,
        archive_source_binding: str,
        authorize_archive: Callable[[str], bool],
        inbox_custody_root: Path,
        authorize_inbox: Callable[[str, str, str], bool],
        delivery_destination: str,
        replica_root: Path,
        scratch_root: Path,
        max_keys: int,
        max_replica_bytes: int,
        authorize_genesis: Callable[[Mapping[str, Any], str], bool],
    ) -> None:
        self.state_root = _private_directory(state_root, label="witness state directory")
        self.signing_key_root = _private_directory(
            signing_key_root, label="witness signing-key directory"
        )
        self.scratch_root = _private_directory(
            scratch_root, label="witness scratch directory"
        )
        self.archive_custody_root = _private_directory(
            archive_custody_root, label="witness archive custody directory"
        )
        self.inbox_custody_root = _private_directory(
            inbox_custody_root, label="witness inbox custody directory"
        )

        self.signing_key_path = Path(signing_key_path)
        if self.signing_key_path.parent.resolve() != self.signing_key_root.resolve():
            raise ValueError("signing key must be directly inside its custody directory")
        if not isinstance(pinned_key, PinnedWitnessKey):
            raise ValueError("externally pinned witness public key required")
        if not isinstance(namespace, str) or namespace not in (
            "inbox_retired_event",
            "inbox_retired_task",
        ):
            raise ValueError("unsupported witness inbox namespace")
        if not isinstance(inbox_binding, str) or not _HEX.fullmatch(inbox_binding):
            raise ValueError("invalid witness inbox binding")
        if not isinstance(key_epoch, str) or not _HEX.fullmatch(key_epoch):
            raise ValueError("invalid witness inbox key epoch")
        if not isinstance(archive_anchor_sha256, str) or not _HEX.fullmatch(
            archive_anchor_sha256
        ):
            raise ValueError("invalid pinned archive anchor digest")
        if not isinstance(archive_source_binding, str) or not _HEX.fullmatch(
            archive_source_binding
        ):
            raise ValueError("invalid archive source binding")
        if not callable(authorize_archive) or not callable(authorize_inbox):
            raise ValueError("witness source authorization callbacks required")
        if not callable(authorize_genesis):
            raise ValueError("out-of-band genesis authorization callback required")
        if (
            not isinstance(delivery_destination, str)
            or re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", delivery_destination) is None
        ):
            raise ValueError("invalid witness delivery destination")
        if type(max_keys) is not int or not 0 <= max_keys <= 2**63 - 1:
            raise ValueError("invalid witness projection key limit")
        if type(max_replica_bytes) is not int or max_replica_bytes <= 0:
            raise ValueError("invalid witness replica byte limit")

        self.namespace = namespace
        self.inbox_binding = inbox_binding
        self.key_epoch = key_epoch
        self.archive_root = Path(archive_root)
        self.archive_anchor_sha256 = archive_anchor_sha256
        self.archive_source_binding = archive_source_binding
        self.authorize_archive = authorize_archive
        self.authorize_inbox = authorize_inbox
        self.delivery_destination = delivery_destination
        self.replica_root = Path(replica_root)
        self.max_keys = max_keys
        self.max_replica_bytes = max_replica_bytes
        self.authorize_genesis = authorize_genesis
        if not self.archive_root.is_absolute() or not self.replica_root.is_absolute():
            raise ValueError("archive and replica roots must be absolute")
        roots = [
            self.state_root.resolve(),
            self.signing_key_root.resolve(),
            self.scratch_root.resolve(),
            self.archive_root.resolve(),
            self.archive_custody_root.resolve(),
            self.inbox_custody_root.resolve(),
            self.replica_root.resolve(),
        ]
        for index, left in enumerate(roots):
            if not left.is_absolute():
                raise ValueError("witness roots must be absolute")
            for right in roots[index + 1:]:
                if left == right or left in right.parents or right in left.parents:
                    raise ValueError(
                        "witness state, keys, scratch, archive, custody, and replica roots must be disjoint"
                    )

        self._private_key = _read_private_signing_key(self.signing_key_path)
        public_bytes = self._private_key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        if (
            _KEY_ID.fullmatch(pinned_key.key_id) is None
            or not hmac.compare_digest(public_bytes, pinned_key.public_key_bytes)
            or not hmac.compare_digest(
                hashlib.sha256(public_bytes).hexdigest(),
                pinned_key.fingerprint_sha256,
            )
        ):
            raise QueueUnavailable("witness signing key does not match pinned public key")
        self.pinned_key = pinned_key
        self.db_path = self.state_root / "witness.sqlite"
        _ensure_new_database(self.db_path, self.state_root)
        self._initialize_database()

    def _connect(self) -> sqlite3.Connection:
        _ensure_new_database(self.db_path, self.state_root)
        connection = sqlite3.connect(
            self.db_path, timeout=10, isolation_level=None
        )
        connection.row_factory = sqlite3.Row
        try:
            journal = connection.execute("PRAGMA journal_mode=DELETE").fetchone()[0]
            if journal.lower() != "delete":
                raise QueueUnavailable("witness database journal mode invalid")
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA busy_timeout=10000")
            if connection.execute("PRAGMA synchronous").fetchone()[0] != 2:
                raise QueueUnavailable("witness database durability mode invalid")
            return connection
        except BaseException:
            connection.close()
            raise

    def _initialize_database(self) -> None:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS witness_receipt (
                    sequence INTEGER PRIMARY KEY CHECK(sequence >= 0),
                    receipt_sha256 TEXT NOT NULL UNIQUE,
                    receipt BLOB NOT NULL,
                    committed_at_ns INTEGER NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS witness_head (
                    singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                    sequence INTEGER NOT NULL,
                    receipt_sha256 TEXT NOT NULL UNIQUE,
                    FOREIGN KEY(sequence) REFERENCES witness_receipt(sequence)
                )
                """
            )
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _open_archive_reader(self):
        return open_custodied_reader(
            self.archive_root,
            self.archive_custody_root,
            expected_anchor_sha256=self.archive_anchor_sha256,
            source_binding=self.archive_source_binding,
            authorize=self.authorize_archive,
        )

    def _check_candidate_identity(self, payload: Mapping[str, Any]) -> None:
        if (
            payload["namespace"] != self.namespace
            or payload["binding"] != self.inbox_binding
            or payload["key_epoch"] != self.key_epoch
            or payload["cold_manifest_generation"] is None
            or payload["cold_manifest_sha256"] is None
        ):
            raise QueueUnavailable("witness candidate identity or cold enrollment mismatch")

    def _sign(self, payload: Mapping[str, Any]) -> bytes:
        unsigned = {
            "schema": _RECEIPT_SCHEMA,
            "key_id": self.pinned_key.key_id,
            "payload": dict(payload),
        }
        signature = self._private_key.sign(_canonical(unsigned))
        raw = _canonical(
            {
                **unsigned,
                "signature": base64.b64encode(signature).decode("ascii"),
            }
        )
        verified = verify_signed_receipt(raw, pinned_key=self.pinned_key)
        if _canonical(verified.payload) != _canonical(payload):
            raise QueueUnavailable("witness signer produced a different payload")
        return raw

    def _verify_cold_audit(self, payload: Mapping[str, Any], snapshot) -> None:
        audit = snapshot.audit()
        manifest = snapshot.manifest
        counts = {
            f"{partition:02x}": audit["partition_rows"].get(partition, 0)
            for partition in range(256)
        }
        if (
            audit["status"] != "verified"
            or audit["rows"] != payload["tombstone_count"]
            or counts != payload["partition_counts"]
            or audit["partition_roots_sha256"] != payload["partition_roots_sha256"]
            or audit["content_root_sha256"] != payload["content_root_sha256"]
            or audit["manifest_sha256"] != payload["cold_manifest_sha256"]
            or audit["manifest_generation"] != payload["cold_manifest_generation"]
            or manifest["namespace"] != payload["namespace"]
            or manifest["binding"] != payload["binding"]
            or manifest["key_epoch"] != payload["key_epoch"]
        ):
            raise QueueUnavailable("witness restored cold audit differs from candidate")

    def _verify_genesis_candidate(self, payload: Mapping[str, Any], replica_id: str) -> None:
        if _REPLICA_ID.fullmatch(replica_id) is None:
            raise QueueUnavailable("witness replica locator invalid")
        reader = self._open_archive_reader()
        identity = open_custodied_inbox_identity(
            self.inbox_custody_root,
            expected_binding=self.inbox_binding,
            expected_key_epoch=self.key_epoch,
            archive_reader=reader,
            authorize=self.authorize_inbox,
        )
        projection = verify_inbox_archive_projection(
            reader,
            payload,
            inbox_binding=identity.binding,
            inbox_key=identity.key,
            inbox_source_id=identity.source_id,
            inbox_owner=identity.owner,
            delivery_destination=self.delivery_destination,
            scratch_root=self.scratch_root,
            max_keys=self.max_keys,
        )
        raw, receipt = _load_receipt(self.replica_root, replica_id)
        receipt_sha256 = hashlib.sha256(raw).hexdigest()
        if (
            receipt_sha256 != payload["replica_receipt_sha256"]
            or receipt["replica_id"] != replica_id
            or receipt["namespace"] != payload["namespace"]
            or receipt["binding"] != payload["binding"]
            or receipt["key_epoch"] != payload["key_epoch"]
            or receipt["manifest_sha256"] != payload["cold_manifest_sha256"]
            or receipt["manifest_generation"] != payload["cold_manifest_generation"]
            or receipt["total_bytes"] > self.max_replica_bytes
            or payload["cold_manifest_generation"] != 0
            or projection.projected_keys != payload["tombstone_count"]
        ):
            raise QueueUnavailable("witness genesis replica or projection commitment mismatch")
        verified = verify_cold_replica(
            self.replica_root,
            replica_id,
            expected_manifest_sha256=payload["cold_manifest_sha256"],
            expected_receipt_sha256=payload["replica_receipt_sha256"],
        )
        if (
            verified.replica_id != replica_id
            or verified.manifest_generation != 0
            or verified.content_root_sha256 != payload["content_root_sha256"]
            or verified.total_bytes > self.max_replica_bytes
        ):
            raise QueueUnavailable("witness genesis replica verification mismatch")
        with tempfile.TemporaryDirectory(
            prefix="assistx-witness-genesis-", dir=self.scratch_root
        ) as work:
            restored = restore_cold_replica(
                self.replica_root,
                replica_id,
                Path(work) / "restored",
                expected_manifest_sha256=payload["cold_manifest_sha256"],
                expected_receipt_sha256=payload["replica_receipt_sha256"],
            )
            if (
                restored.manifest["generation"] != 0
                or restored.manifest["previous_manifest_sha256"] is not None
            ):
                raise QueueUnavailable("witness genesis cold manifest is not generation zero")
            self._verify_cold_audit(payload, restored)

    def _persist_receipt(
        self,
        raw: bytes,
        *,
        expected_sequence: int | None,
        expected_receipt_sha256: str | None,
    ) -> bytes:
        verified = verify_signed_receipt(raw, pinned_key=self.pinned_key)
        payload = verified.payload
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT h.sequence, h.receipt_sha256,
                       r.receipt_sha256 AS stored_receipt_sha256, r.receipt
                FROM witness_head AS h
                JOIN witness_receipt AS r ON r.sequence = h.sequence
                WHERE h.singleton = 1
                """
            ).fetchone()
            history_count = connection.execute(
                "SELECT count(*) FROM witness_receipt"
            ).fetchone()[0]
            if expected_sequence is None:
                if row is not None or history_count != 0:
                    raise QueueUnavailable("witness genesis already enrolled")
            elif (
                row is None
                or row["sequence"] != expected_sequence
                or row["receipt_sha256"] != expected_receipt_sha256
                or history_count != expected_sequence + 1
            ):
                raise QueueUnavailable("witness durable CAS conflict")
            else:
                current_raw = bytes(row["receipt"])
                current = verify_signed_receipt(
                    current_raw, pinned_key=self.pinned_key
                )
                if (
                    current.digest_sha256 != expected_receipt_sha256
                    or row["stored_receipt_sha256"] != expected_receipt_sha256
                    or current.payload["sequence"] != expected_sequence
                ):
                    raise QueueUnavailable("witness stored predecessor receipt invalid")
            connection.execute(
                "INSERT INTO witness_receipt VALUES(?,?,?,?)",
                (
                    payload["sequence"],
                    verified.digest_sha256,
                    raw,
                    time.time_ns(),
                ),
            )
            if expected_sequence is None:
                connection.execute(
                    "INSERT INTO witness_head VALUES(1,?,?)",
                    (payload["sequence"], verified.digest_sha256),
                )
            else:
                changed = connection.execute(
                    """
                    UPDATE witness_head
                    SET sequence = ?, receipt_sha256 = ?
                    WHERE singleton = 1 AND sequence = ? AND receipt_sha256 = ?
                    """,
                    (
                        payload["sequence"],
                        verified.digest_sha256,
                        expected_sequence,
                        expected_receipt_sha256,
                    ),
                ).rowcount
                if changed != 1:
                    raise QueueUnavailable("witness durable CAS conflict")
            connection.commit()
        except sqlite3.IntegrityError as exc:
            connection.rollback()
            raise QueueUnavailable("witness receipt sequence or digest already exists") from exc
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

        latest = self.read_latest()
        if latest is None or not hmac.compare_digest(latest, raw):
            raise QueueUnavailable("witness committed receipt read-back mismatch")
        return latest

    def enroll_genesis(
        self,
        payload: Mapping[str, Any],
        *,
        replica_id: str,
    ) -> bytes:
        """Enroll one verified genesis only after out-of-band custodian approval."""
        candidate = _validate_payload(dict(payload))
        self._check_candidate_identity(candidate)
        if (
            candidate["sequence"] != 0
            or candidate["previous_receipt_sha256"] is not None
            or not isinstance(replica_id, str)
            or _REPLICA_ID.fullmatch(replica_id) is None
        ):
            raise QueueUnavailable("witness genesis payload or replica locator invalid")
        try:
            authorized = self.authorize_genesis(candidate, replica_id) is True
        except Exception as exc:
            raise QueueUnavailable("witness genesis authorization unavailable") from exc
        if not authorized:
            raise QueueUnavailable("witness genesis enrollment unauthorized")
        self._verify_genesis_candidate(candidate, replica_id)
        raw = self._sign(candidate)
        return self._persist_receipt(
            raw,
            expected_sequence=None,
            expected_receipt_sha256=None,
        )

    def read_latest(self) -> bytes | None:
        connection = self._connect()
        try:
            connection.execute("PRAGMA query_only=ON")
            head = connection.execute(
                "SELECT sequence, receipt_sha256 FROM witness_head WHERE singleton = 1"
            ).fetchone()
            if head is None:
                if connection.execute("SELECT count(*) FROM witness_receipt").fetchone()[0] != 0:
                    raise QueueUnavailable("witness history exists without a durable head")
                return None
            row = connection.execute(
                """
                SELECT h.sequence, h.receipt_sha256,
                       r.receipt_sha256 AS stored_receipt_sha256, r.receipt
                FROM witness_head AS h
                JOIN witness_receipt AS r ON r.sequence = h.sequence
                WHERE h.singleton = 1
                """
            ).fetchone()
            history = connection.execute(
                "SELECT count(*) AS n, min(sequence) AS lo, max(sequence) AS hi FROM witness_receipt"
            ).fetchone()
            if (
                row is None
                or history["n"] != head["sequence"] + 1
                or history["lo"] != 0
                or history["hi"] != head["sequence"]
            ):
                raise QueueUnavailable("witness receipt history is incomplete or forked")
        except sqlite3.Error as exc:
            raise QueueUnavailable("witness head read failed") from exc
        finally:
            connection.close()
        if row is None:
            return None
        raw = bytes(row["receipt"])
        verified = verify_signed_receipt(raw, pinned_key=self.pinned_key)
        if (
            verified.payload["sequence"] != row["sequence"]
            or verified.digest_sha256 != row["receipt_sha256"]
            or row["stored_receipt_sha256"] != row["receipt_sha256"]
        ):
            raise QueueUnavailable("witness durable head and signed receipt diverged")
        self._check_candidate_identity(verified.payload)
        return raw

    def compare_and_swap(
        self,
        *,
        expected_sequence: int,
        expected_receipt_sha256: str,
        payload: Mapping[str, Any],
        replica_id: str | None = None,
    ) -> bytes:
        """Verify from witness-owned roots, then atomically advance the signed head."""
        if (
            type(expected_sequence) is not int
            or expected_sequence < 0
            or not isinstance(expected_receipt_sha256, str)
            or not _HEX.fullmatch(expected_receipt_sha256)
            or not isinstance(replica_id, str)
            or _REPLICA_ID.fullmatch(replica_id) is None
        ):
            raise QueueUnavailable("witness CAS request identity invalid")
        current_raw = self.read_latest()
        if current_raw is None:
            raise QueueUnavailable("witness genesis has not been enrolled")
        current = verify_signed_receipt(current_raw, pinned_key=self.pinned_key)
        if (
            current.payload["sequence"] != expected_sequence
            or current.digest_sha256 != expected_receipt_sha256
        ):
            raise QueueUnavailable("witness expected head is stale")
        candidate = _validate_successor(current, dict(payload))
        self._check_candidate_identity(candidate)

        reader = self._open_archive_reader()
        verify_inbox_replica_handoff_from_custody(
            current_raw,
            candidate,
            pinned_key=self.pinned_key,
            archive_reader=reader,
            inbox_custody_root=self.inbox_custody_root,
            authorize_inbox=self.authorize_inbox,
            delivery_destination=self.delivery_destination,
            replica_root=self.replica_root,
            replica_id=replica_id,
            scratch_root=self.scratch_root,
            max_keys=self.max_keys,
            max_replica_bytes=self.max_replica_bytes,
        )

        raw = self._sign(candidate)
        return self._persist_receipt(
            raw,
            expected_sequence=expected_sequence,
            expected_receipt_sha256=expected_receipt_sha256,
        )
