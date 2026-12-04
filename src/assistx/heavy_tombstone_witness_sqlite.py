"""Durable append-only SQLite backend for the monotonic tombstone witness.

This is a deployable storage component, not by itself an independent witness.
Run it inside the separately administered witness process, keep the signing key
outside the database, and do not expose the backend around the service policy
wrapper. Whole-database rollback still requires an external monotonic anchor.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import sqlite3
import stat
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from .heavy_task_queue import QueueUnavailable
from .heavy_tombstone_witness import (
    PinnedWitnessKey,
    VerifiedWitnessReceipt,
    _KEY_ID,
    _RECEIPT_SCHEMA,
    _canonical,
    _validate_payload,
    _validate_successor,
    verify_signed_receipt,
)

_SCHEMA_VERSION = 1
_APPLICATION_ID = 0x48545731  # HTW1


def _normalized_sql(value: str | None) -> str:
    return "".join((value or "").upper().split())


def _public_key_bytes(private_key: Ed25519PrivateKey) -> bytes:
    return private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )


def _signed_receipt(private_key: Ed25519PrivateKey, key_id: str, payload: Mapping[str, Any]) -> bytes:
    unsigned = {
        "schema": _RECEIPT_SCHEMA,
        "key_id": key_id,
        "payload": dict(payload),
    }
    signature = private_key.sign(_canonical(unsigned))
    return _canonical(
        {
            **unsigned,
            "signature": base64.b64encode(signature).decode("ascii"),
        }
    )


class SQLiteMonotonicCheckpointWitness:
    """Append-only, FULL-synchronous receipt store implementing witness CAS."""

    def __init__(
        self,
        path: str | Path,
        *,
        private_key: Ed25519PrivateKey,
        authorize: Callable[[str], bool],
    ) -> None:
        self.path = Path(path)
        if (
            not self.path.is_absolute()
            or not isinstance(private_key, Ed25519PrivateKey)
            or not callable(authorize)
        ):
            raise ValueError("invalid SQLite witness configuration")
        self.private_key = private_key
        self.authorize = authorize
        public_bytes = _public_key_bytes(private_key)
        self.pinned_key = PinnedWitnessKey(
            key_id=self._read_key_id(),
            public_key_bytes=public_bytes,
            fingerprint_sha256=hashlib.sha256(public_bytes).hexdigest(),
        )
        self.key_id = self.pinned_key.key_id
        self._check_path()
        self._check_authority()
        self.read_latest()

    @classmethod
    def create(
        cls,
        path: str | Path,
        *,
        key_id: str,
        private_key: Ed25519PrivateKey,
        genesis_payload: Mapping[str, Any],
        authorize: Callable[[str], bool],
    ) -> "SQLiteMonotonicCheckpointWitness":
        """Provision one genesis receipt; this is an out-of-band admin operation."""
        target = Path(path)
        if (
            not target.is_absolute()
            or not isinstance(key_id, str)
            or _KEY_ID.fullmatch(key_id) is None
            or not isinstance(private_key, Ed25519PrivateKey)
            or not callable(authorize)
        ):
            raise ValueError("invalid witness genesis configuration")
        cls._check_parent(target)
        public_bytes = _public_key_bytes(private_key)
        pinned = PinnedWitnessKey(
            key_id=key_id,
            public_key_bytes=public_bytes,
            fingerprint_sha256=hashlib.sha256(public_bytes).hexdigest(),
        )
        payload = _validate_payload(dict(genesis_payload))
        if payload["sequence"] != 0 or payload["previous_receipt_sha256"] is not None:
            raise QueueUnavailable("witness genesis must be sequence zero without a predecessor")
        if authorize(key_id) is not True:
            raise QueueUnavailable("witness genesis authorization denied")
        raw = _signed_receipt(private_key, key_id, payload)
        verified = verify_signed_receipt(raw, pinned_key=pinned)
        try:
            target.lstat()
        except FileNotFoundError:
            pass
        else:
            raise QueueUnavailable("witness database already exists")
        fd = os.open(
            target,
            os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        os.close(fd)
        connection = sqlite3.connect(target, timeout=3, isolation_level=None)
        try:
            mode = connection.execute("PRAGMA journal_mode=DELETE").fetchone()[0]
            if str(mode).lower() != "delete":
                raise QueueUnavailable("witness database requires rollback-journal mode")
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("BEGIN IMMEDIATE")
            cls._create_schema(connection)
            connection.execute(
                "INSERT INTO witness_meta VALUES(1,?,?,?,?)",
                (
                    _SCHEMA_VERSION,
                    key_id,
                    pinned.fingerprint_sha256,
                    verified.digest_sha256,
                ),
            )
            connection.execute(
                "INSERT INTO witness_receipt VALUES(?,?,?,?,?)",
                (0, verified.digest_sha256, None, raw, time.time_ns()),
            )
            if authorize(key_id) is not True:
                raise QueueUnavailable("witness genesis authorization revoked")
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()
        cls._fsync_file_and_parent(target)
        return cls(target, private_key=private_key, authorize=authorize)

    @classmethod
    def from_private_key_file(
        cls,
        path: str | Path,
        *,
        private_key_path: str | Path,
        authorize: Callable[[str], bool],
    ) -> "SQLiteMonotonicCheckpointWitness":
        """Load an Ed25519 PEM key from a private, owner-controlled file."""
        key_path = Path(private_key_path)
        if not key_path.is_absolute():
            raise ValueError("absolute witness private-key path required")
        try:
            parent = key_path.parent.lstat()
            target = key_path.lstat()
            if (
                not stat.S_ISDIR(parent.st_mode)
                or parent.st_uid != os.geteuid()
                or parent.st_mode & 0o077
                or key_path.parent.resolve(strict=True) != key_path.parent
                or not stat.S_ISREG(target.st_mode)
                or target.st_uid != os.geteuid()
                or target.st_mode & 0o077
                or target.st_nlink != 1
                or target.st_size > 16384
            ):
                raise QueueUnavailable("witness private-key custody invalid")
            fd = os.open(key_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except OSError as exc:
            raise QueueUnavailable("witness private-key custody unavailable") from exc
        try:
            raw = os.read(fd, 16385)
        finally:
            os.close(fd)
        if not raw or len(raw) > 16384:
            raise QueueUnavailable("witness private-key size invalid")
        try:
            private_key = serialization.load_pem_private_key(raw, password=None)
        except (TypeError, ValueError) as exc:
            raise QueueUnavailable("witness private-key encoding invalid") from exc
        if not isinstance(private_key, Ed25519PrivateKey):
            raise QueueUnavailable("witness private key must be Ed25519")
        return cls(path, private_key=private_key, authorize=authorize)

    @staticmethod
    def _create_schema(connection: sqlite3.Connection) -> None:
        connection.execute(
            "CREATE TABLE witness_meta ("
            "singleton INTEGER PRIMARY KEY CHECK(singleton=1),"
            "schema_version INTEGER NOT NULL CHECK(schema_version=1),"
            "key_id TEXT NOT NULL,"
            "public_key_sha256 TEXT NOT NULL CHECK(length(public_key_sha256)=64),"
            "genesis_digest_sha256 TEXT NOT NULL CHECK(length(genesis_digest_sha256)=64)"
            ") WITHOUT ROWID"
        )
        connection.execute(
            "CREATE TABLE witness_receipt ("
            "sequence INTEGER PRIMARY KEY CHECK(sequence>=0),"
            "digest_sha256 TEXT NOT NULL UNIQUE CHECK(length(digest_sha256)=64),"
            "previous_digest_sha256 TEXT,"
            "receipt BLOB NOT NULL,"
            "created_ns INTEGER NOT NULL CHECK(created_ns>0)"
            ") WITHOUT ROWID"
        )
        connection.execute(
            "CREATE TRIGGER witness_receipt_no_update BEFORE UPDATE ON witness_receipt "
            "BEGIN SELECT RAISE(ABORT,'append-only witness receipts'); END"
        )
        connection.execute(
            "CREATE TRIGGER witness_receipt_no_delete BEFORE DELETE ON witness_receipt "
            "BEGIN SELECT RAISE(ABORT,'append-only witness receipts'); END"
        )
        connection.execute(
            "CREATE TRIGGER witness_meta_no_update BEFORE UPDATE ON witness_meta "
            "BEGIN SELECT RAISE(ABORT,'immutable witness metadata'); END"
        )
        connection.execute(
            "CREATE TRIGGER witness_meta_no_delete BEFORE DELETE ON witness_meta "
            "BEGIN SELECT RAISE(ABORT,'immutable witness metadata'); END"
        )
        connection.execute(f"PRAGMA application_id={_APPLICATION_ID}")
        connection.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")

    @staticmethod
    def _check_parent(path: Path) -> None:
        try:
            parent = path.parent.lstat()
            resolved = path.parent.resolve(strict=True)
        except OSError as exc:
            raise QueueUnavailable("witness database parent unavailable") from exc
        if (
            not stat.S_ISDIR(parent.st_mode)
            or parent.st_uid != os.geteuid()
            or parent.st_mode & 0o077
            or resolved != path.parent
        ):
            raise QueueUnavailable("witness database parent custody invalid")

    def _check_path(self) -> None:
        self._check_parent(self.path)
        try:
            target = self.path.lstat()
        except OSError as exc:
            raise QueueUnavailable("witness database unavailable") from exc
        if (
            not stat.S_ISREG(target.st_mode)
            or target.st_uid != os.geteuid()
            or target.st_mode & 0o077
            or target.st_nlink != 1
        ):
            raise QueueUnavailable("witness database custody invalid")

    def _check_authority(self) -> None:
        if self.authorize(self.key_id) is not True:
            raise QueueUnavailable("witness service authorization denied")

    def _read_key_id(self) -> str:
        self._check_path()
        connection = sqlite3.connect(
            self.path.as_uri() + "?mode=ro", uri=True, timeout=3, isolation_level=None
        )
        try:
            connection.execute("PRAGMA query_only=ON")
            row = connection.execute(
                "SELECT key_id FROM witness_meta WHERE singleton=1"
            ).fetchone()
        except sqlite3.Error as exc:
            raise QueueUnavailable("witness metadata unavailable") from exc
        finally:
            connection.close()
        if row is None or not isinstance(row[0], str) or _KEY_ID.fullmatch(row[0]) is None:
            raise QueueUnavailable("witness metadata key identity invalid")
        return row[0]

    @staticmethod
    def _validate_schema(connection: sqlite3.Connection) -> None:
        if (
            connection.execute("PRAGMA application_id").fetchone()[0] != _APPLICATION_ID
            or connection.execute("PRAGMA user_version").fetchone()[0] != _SCHEMA_VERSION
        ):
            raise QueueUnavailable("witness database application/schema version mismatch")
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }
        if tables != {"witness_meta", "witness_receipt"}:
            raise QueueUnavailable("witness database table inventory mismatch")
        definitions = {
            row[0]: _normalized_sql(row[1])
            for row in connection.execute(
                "SELECT name,sql FROM sqlite_master WHERE type='table' AND name IN ('witness_meta','witness_receipt')"
            )
        }
        meta_columns = [
            (row[1], row[2].upper(), row[3], row[5])
            for row in connection.execute("PRAGMA table_info(witness_meta)")
        ]
        receipt_columns = [
            (row[1], row[2].upper(), row[3], row[5])
            for row in connection.execute("PRAGMA table_info(witness_receipt)")
        ]
        if (
            meta_columns
            != [
                ("singleton", "INTEGER", 1, 1),
                ("schema_version", "INTEGER", 1, 0),
                ("key_id", "TEXT", 1, 0),
                ("public_key_sha256", "TEXT", 1, 0),
                ("genesis_digest_sha256", "TEXT", 1, 0),
            ]
            or receipt_columns
            != [
                ("sequence", "INTEGER", 1, 1),
                ("digest_sha256", "TEXT", 1, 0),
                ("previous_digest_sha256", "TEXT", 0, 0),
                ("receipt", "BLOB", 1, 0),
                ("created_ns", "INTEGER", 1, 0),
            ]
            or connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%' LIMIT 1"
            ).fetchone() is not None
            or connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='view' LIMIT 1"
            ).fetchone() is not None
            or "WITHOUTROWID" not in definitions.get("witness_meta", "")
            or "CHECK(SINGLETON=1)" not in definitions.get("witness_meta", "")
            or "CHECK(SCHEMA_VERSION=1)" not in definitions.get("witness_meta", "")
            or "CHECK(LENGTH(PUBLIC_KEY_SHA256)=64)" not in definitions.get("witness_meta", "")
            or "CHECK(LENGTH(GENESIS_DIGEST_SHA256)=64)" not in definitions.get("witness_meta", "")
            or "WITHOUTROWID" not in definitions.get("witness_receipt", "")
            or "CHECK(SEQUENCE>=0)" not in definitions.get("witness_receipt", "")
            or "UNIQUE" not in definitions.get("witness_receipt", "")
            or "CHECK(LENGTH(DIGEST_SHA256)=64)" not in definitions.get("witness_receipt", "")
            or "CHECK(CREATED_NS>0)" not in definitions.get("witness_receipt", "")
        ):
            raise QueueUnavailable("witness database table schema mismatch")
        triggers = {
            row[0]: _normalized_sql(row[1])
            for row in connection.execute(
                "SELECT name,sql FROM sqlite_master WHERE type='trigger'"
            )
        }
        expected = {
            "witness_receipt_no_update",
            "witness_receipt_no_delete",
            "witness_meta_no_update",
            "witness_meta_no_delete",
        }
        if set(triggers) != expected:
            raise QueueUnavailable("witness append-only trigger inventory mismatch")
        for name, definition in triggers.items():
            target = "WITNESS_META" if name.startswith("witness_meta") else "WITNESS_RECEIPT"
            action = "BEFOREUPDATEON" if name.endswith("no_update") else "BEFOREDELETEON"
            if action + target not in definition or "RAISE(ABORT" not in definition:
                raise QueueUnavailable("witness append-only trigger definition mismatch")

    def _verify_chain(
        self, connection: sqlite3.Connection
    ) -> VerifiedWitnessReceipt:
        self._validate_schema(connection)
        meta = connection.execute(
            "SELECT schema_version,key_id,public_key_sha256,genesis_digest_sha256 "
            "FROM witness_meta WHERE singleton=1"
        ).fetchone()
        if (
            meta is None
            or meta[0] != _SCHEMA_VERSION
            or meta[1] != self.key_id
            or meta[2] != self.pinned_key.fingerprint_sha256
            or not isinstance(meta[3], str)
            or not re.fullmatch(r"[0-9a-f]{64}", meta[3])
        ):
            raise QueueUnavailable("witness metadata does not match signing key")
        previous: VerifiedWitnessReceipt | None = None
        count = 0
        for row in connection.execute(
            "SELECT sequence,digest_sha256,previous_digest_sha256,receipt,created_ns "
            "FROM witness_receipt ORDER BY sequence"
        ):
            sequence, digest, previous_digest, raw, created_ns = row
            if (
                type(sequence) is not int
                or sequence != count
                or not isinstance(digest, str)
                or not re.fullmatch(r"[0-9a-f]{64}", digest)
                or (previous is None and previous_digest is not None)
                or (previous is not None and previous_digest != previous.digest_sha256)
                or type(raw) is not bytes
                or type(created_ns) is not int
                or created_ns <= 0
            ):
                raise QueueUnavailable("witness receipt log sequence or predecessor mismatch")
            verified = verify_signed_receipt(raw, pinned_key=self.pinned_key)
            if verified.digest_sha256 != digest or verified.payload["sequence"] != sequence:
                raise QueueUnavailable("witness receipt log digest or sequence mismatch")
            if previous is None:
                if verified.payload["previous_receipt_sha256"] is not None:
                    raise QueueUnavailable("witness genesis receipt predecessor invalid")
                if digest != meta[3]:
                    raise QueueUnavailable("witness genesis digest does not match metadata")
            else:
                _validate_successor(previous, verified.payload)
            previous = verified
            count += 1
        if previous is None or count != previous.payload["sequence"] + 1:
            raise QueueUnavailable("witness receipt log is empty or incomplete")
        return previous

    def _prepare_successor_receipt(
        self,
        *,
        expected_sequence: int,
        expected_receipt_sha256: str,
        payload: Mapping[str, Any],
    ) -> bytes:
        """Sign a successor without persisting it; external anchor commits first."""
        current_raw = self.read_latest()
        current = verify_signed_receipt(current_raw, pinned_key=self.pinned_key)
        if (
            current.payload["sequence"] != expected_sequence
            or not hmac.compare_digest(current.digest_sha256, expected_receipt_sha256)
        ):
            raise QueueUnavailable("witness prepare predecessor changed")
        candidate = _validate_successor(current, dict(payload))
        return _signed_receipt(self.private_key, self.key_id, candidate)

    def _append_anchored_receipt(
        self,
        *,
        expected_sequence: int,
        expected_receipt_sha256: str,
        receipt_raw: bytes,
    ) -> bytes:
        """Persist an already externally anchored receipt; idempotent on replay."""
        if type(receipt_raw) is not bytes:
            raise ValueError("anchored witness receipt must be bytes")
        candidate = verify_signed_receipt(receipt_raw, pinned_key=self.pinned_key)
        self._check_authority()
        self._check_path()
        connection = sqlite3.connect(self.path, timeout=3, isolation_level=None)
        try:
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA synchronous=FULL")
            if str(connection.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "delete":
                raise QueueUnavailable("witness append requires rollback-journal mode")
            connection.execute("BEGIN IMMEDIATE")
            current = self._verify_chain(connection)
            if current.digest_sha256 == candidate.digest_sha256:
                connection.commit()
                already_persisted = True
            else:
                already_persisted = False
            if not already_persisted:
                if (
                    current.payload["sequence"] != expected_sequence
                    or not hmac.compare_digest(current.digest_sha256, expected_receipt_sha256)
                ):
                    raise QueueUnavailable("anchored witness append predecessor changed")
                _validate_successor(current, candidate.payload)
                connection.execute(
                    "INSERT INTO witness_receipt VALUES(?,?,?,?,?)",
                    (
                        candidate.payload["sequence"],
                        candidate.digest_sha256,
                        current.digest_sha256,
                        receipt_raw,
                        time.time_ns(),
                    ),
                )
                self._check_authority()
                connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()
        self._fsync_file_and_parent(self.path)
        return receipt_raw

    def read_latest(self) -> bytes:
        self._check_authority()
        self._check_path()
        connection = sqlite3.connect(
            self.path.as_uri() + "?mode=ro", uri=True, timeout=3, isolation_level=None
        )
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only=ON")
            connection.execute("BEGIN")
            latest = self._verify_chain(connection)
            self._check_authority()
            connection.commit()
            return latest.raw
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def compare_and_swap(
        self,
        *,
        expected_sequence: int,
        expected_receipt_sha256: str,
        payload: Mapping[str, Any],
    ) -> bytes:
        if (
            type(expected_sequence) is not int
            or expected_sequence < 0
            or not isinstance(expected_receipt_sha256, str)
            or re.fullmatch(r"[0-9a-f]{64}", expected_receipt_sha256) is None
            or not isinstance(payload, Mapping)
        ):
            raise ValueError("invalid witness CAS request")
        self._check_authority()
        self._check_path()
        connection = sqlite3.connect(self.path, timeout=3, isolation_level=None)
        try:
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA synchronous=FULL")
            journal = connection.execute("PRAGMA journal_mode").fetchone()[0]
            if str(journal).lower() != "delete":
                raise QueueUnavailable("witness CAS requires rollback-journal mode")
            connection.execute("BEGIN IMMEDIATE")
            current = self._verify_chain(connection)
            if (
                current.payload["sequence"] != expected_sequence
                or not hmac.compare_digest(current.digest_sha256, expected_receipt_sha256)
            ):
                raise QueueUnavailable("witness CAS conflict")
            candidate = _validate_successor(current, dict(payload))
            raw = _signed_receipt(self.private_key, self.key_id, candidate)
            verified = verify_signed_receipt(raw, pinned_key=self.pinned_key)
            connection.execute(
                "INSERT INTO witness_receipt VALUES(?,?,?,?,?)",
                (
                    candidate["sequence"],
                    verified.digest_sha256,
                    current.digest_sha256,
                    raw,
                    time.time_ns(),
                ),
            )
            self._check_authority()
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()
        self._fsync_file_and_parent(self.path)
        return raw

    @staticmethod
    def _fsync_file_and_parent(path: Path) -> None:
        file_fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            os.fsync(file_fd)
        finally:
            os.close(file_fd)
        directory_fd = os.open(
            path.parent,
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
