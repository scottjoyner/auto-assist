"""Independent monotonic anchor protocol, service store, and HTTPS client.

The anchor is a separately administered trust domain. Its service retains every
signed witness receipt and advances by atomic compare-and-swap. The witness's
local SQLite log can then be replayed forward after an old backup is restored.
The anchor database itself still needs stronger anti-rollback custody (TPM,
managed append-only service, or an independently administered quorum).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import sqlite3
import ssl
import stat
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from fastapi import FastAPI, HTTPException, Request

from .heavy_task_queue import QueueUnavailable
from .heavy_tombstone_witness import (
    _KEY_ID,
    PinnedWitnessKey,
    VerifiedWitnessReceipt,
    _canonical,
    _strict_json,
    _validate_successor,
    verify_signed_receipt,
)

_ANCHOR_ENVELOPE = "heavy-tombstone-anchor-receipt.v1"
_ANCHOR_PAYLOAD = "heavy-tombstone-monotonic-anchor.v1"
_SCHEMA_VERSION = 1
_APPLICATION_ID = 0x48544131  # HTA1
_ANCHOR_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}\Z")
_HEX = re.compile(r"[0-9a-f]{64}\Z")
_MAX_RECORD = 512 * 1024
_MAX_HISTORY = 4096
_MAX_HISTORY_PAGE = 1


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _unb64(value: Any) -> bytes:
    if not isinstance(value, str):
        raise QueueUnavailable("anchor receipt encoding invalid")
    try:
        raw = base64.b64decode(value, validate=True)
    except (ValueError, TypeError) as exc:
        raise QueueUnavailable("anchor receipt encoding invalid") from exc
    if not raw or len(raw) > _MAX_RECORD or _b64(raw) != value:
        raise QueueUnavailable("anchor receipt size or canonical base64 invalid")
    return raw


def _json_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate JSON key")
        value[key] = item
    return value


def _json_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant: {value}")


def _decode_json(raw: bytes) -> Any:
    if type(raw) is not bytes or not raw or len(raw) > _MAX_RECORD:
        raise QueueUnavailable("anchor response size invalid")
    try:
        return json.loads(raw.decode("utf-8", "strict"), object_pairs_hook=_json_pairs, parse_constant=_json_constant)
    except (ValueError, UnicodeError, TypeError, RecursionError) as exc:
        raise QueueUnavailable("anchor response JSON invalid") from exc


def _public_bytes(private_key: Ed25519PrivateKey) -> bytes:
    return private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )


@dataclass(frozen=True)
class PinnedAnchorKey:
    key_id: str
    public_key_bytes: bytes
    fingerprint_sha256: str

    def __post_init__(self) -> None:
        if (
            not isinstance(self.key_id, str)
            or _KEY_ID.fullmatch(self.key_id) is None
            or type(self.public_key_bytes) is not bytes
            or len(self.public_key_bytes) != 32
            or not isinstance(self.fingerprint_sha256, str)
            or _HEX.fullmatch(self.fingerprint_sha256) is None
            or not hmac.compare_digest(_sha(self.public_key_bytes), self.fingerprint_sha256)
        ):
            raise ValueError("invalid pinned monotonic-anchor key")
        try:
            Ed25519PublicKey.from_public_bytes(self.public_key_bytes)
        except ValueError as exc:
            raise ValueError("invalid Ed25519 monotonic-anchor key") from exc


@dataclass(frozen=True)
class VerifiedAnchorReceipt:
    raw: bytes
    digest_sha256: str
    key_id: str
    anchor_id: str
    sequence: int
    previous_anchor_sha256: str | None
    witness: VerifiedWitnessReceipt


class MonotonicAnchor(Protocol):
    anchor_id: str

    def read_latest(self) -> bytes | None: ...

    def read_history_after(
        self, *, expected_sequence: int, expected_witness_receipt_sha256: str
    ) -> tuple[bytes, ...]: ...

    def compare_and_swap(
        self,
        *,
        expected_sequence: int,
        expected_anchor_sha256: str,
        witness_receipt: bytes,
    ) -> bytes: ...


def _sign_anchor(
    private_key: Ed25519PrivateKey,
    key_id: str,
    anchor_id: str,
    witness_receipt: bytes,
    previous_anchor_sha256: str | None,
) -> bytes:
    witness = _strict_json(witness_receipt)
    payload = {
        "schema": _ANCHOR_PAYLOAD,
        "anchor_id": anchor_id,
        "sequence": witness["payload"]["sequence"],
        "previous_anchor_sha256": previous_anchor_sha256,
        "witness_receipt_sha256": _sha(witness_receipt),
        "witness_receipt_b64": _b64(witness_receipt),
    }
    unsigned = {"schema": _ANCHOR_ENVELOPE, "key_id": key_id, "payload": payload}
    return _canonical({**unsigned, "signature": _b64(private_key.sign(_canonical(unsigned)))})


def verify_anchor_receipt(
    raw: bytes,
    *,
    pinned_anchor_key: PinnedAnchorKey,
    pinned_witness_key: PinnedWitnessKey,
    expected_anchor_id: str,
) -> VerifiedAnchorReceipt:
    envelope = _decode_json(raw)
    if (
        not isinstance(envelope, dict)
        or set(envelope) != {"schema", "key_id", "payload", "signature"}
        or envelope["schema"] != _ANCHOR_ENVELOPE
        or envelope["key_id"] != pinned_anchor_key.key_id
        or not isinstance(envelope["signature"], str)
        or _canonical(envelope) != raw
    ):
        raise QueueUnavailable("monotonic-anchor receipt envelope mismatch")
    payload = envelope["payload"]
    fields = {
        "schema",
        "anchor_id",
        "sequence",
        "previous_anchor_sha256",
        "witness_receipt_sha256",
        "witness_receipt_b64",
    }
    if (
        not isinstance(payload, dict)
        or set(payload) != fields
        or payload["schema"] != _ANCHOR_PAYLOAD
        or not isinstance(payload["anchor_id"], str)
        or payload["anchor_id"] != expected_anchor_id
        or _ANCHOR_ID.fullmatch(payload["anchor_id"]) is None
        or type(payload["sequence"]) is not int
        or payload["sequence"] < 0
        or (payload["sequence"] == 0 and payload["previous_anchor_sha256"] is not None)
        or (
            payload["sequence"] > 0
            and (
                not isinstance(payload["previous_anchor_sha256"], str)
                or _HEX.fullmatch(payload["previous_anchor_sha256"]) is None
            )
        )
        or not isinstance(payload["witness_receipt_sha256"], str)
        or _HEX.fullmatch(payload["witness_receipt_sha256"]) is None
    ):
        raise QueueUnavailable("monotonic-anchor receipt payload invalid")
    try:
        signature = base64.b64decode(envelope["signature"], validate=True)
        if len(signature) != 64 or _b64(signature) != envelope["signature"]:
            raise ValueError("signature encoding")
        unsigned = {"schema": _ANCHOR_ENVELOPE, "key_id": pinned_anchor_key.key_id, "payload": payload}
        Ed25519PublicKey.from_public_bytes(pinned_anchor_key.public_key_bytes).verify(signature, _canonical(unsigned))
    except (ValueError, InvalidSignature) as exc:
        raise QueueUnavailable("monotonic-anchor signature invalid") from exc
    witness_raw = _unb64(payload["witness_receipt_b64"])
    if not hmac.compare_digest(_sha(witness_raw), payload["witness_receipt_sha256"]):
        raise QueueUnavailable("monotonic-anchor witness receipt digest mismatch")
    witness = verify_signed_receipt(witness_raw, pinned_key=pinned_witness_key)
    if witness.payload["sequence"] != payload["sequence"]:
        raise QueueUnavailable("monotonic-anchor and witness sequences differ")
    if (payload["sequence"] == 0) != (witness.payload["previous_receipt_sha256"] is None):
        raise QueueUnavailable("monotonic-anchor genesis witness boundary invalid")
    return VerifiedAnchorReceipt(
        raw=raw,
        digest_sha256=_sha(raw),
        key_id=pinned_anchor_key.key_id,
        anchor_id=expected_anchor_id,
        sequence=payload["sequence"],
        previous_anchor_sha256=payload["previous_anchor_sha256"],
        witness=witness,
    )


class SQLiteMonotonicAnchorStore:
    """Independent service-side append-only anchor log; host it separately."""

    def __init__(
        self,
        path: str | Path,
        *,
        anchor_id: str,
        private_key: Ed25519PrivateKey,
        pinned_witness_key: PinnedWitnessKey,
        authorize: Callable[[str], bool],
    ) -> None:
        self.path = Path(path)
        if (
            not self.path.is_absolute()
            or not isinstance(anchor_id, str)
            or _ANCHOR_ID.fullmatch(anchor_id) is None
            or not isinstance(private_key, Ed25519PrivateKey)
            or not callable(authorize)
        ):
            raise ValueError("invalid monotonic-anchor store configuration")
        self.anchor_id = anchor_id
        self.private_key = private_key
        self.pinned_witness_key = pinned_witness_key
        self.authorize = authorize
        public = _public_bytes(private_key)
        self.pinned_anchor_key = PinnedAnchorKey(
            key_id=self._read_key_id(),
            public_key_bytes=public,
            fingerprint_sha256=_sha(public),
        )
        self.key_id = self.pinned_anchor_key.key_id
        self._check_path()
        self._check_authority()
        self.read_latest()

    @classmethod
    def create(
        cls,
        path: str | Path,
        *,
        anchor_id: str,
        key_id: str,
        private_key: Ed25519PrivateKey,
        pinned_witness_key: PinnedWitnessKey,
        genesis_witness_receipt: bytes,
        authorize: Callable[[str], bool],
    ) -> SQLiteMonotonicAnchorStore:
        target = Path(path)
        if (
            not target.is_absolute()
            or _ANCHOR_ID.fullmatch(anchor_id or "") is None
            or _KEY_ID.fullmatch(key_id or "") is None
        ):
            raise ValueError("invalid monotonic-anchor genesis identity")
        cls._check_parent(target)
        public = _public_bytes(private_key)
        pinned_anchor = PinnedAnchorKey(key_id, public, _sha(public))
        genesis = verify_signed_receipt(genesis_witness_receipt, pinned_key=pinned_witness_key)
        if genesis.payload["sequence"] != 0 or genesis.payload["previous_receipt_sha256"] is not None:
            raise QueueUnavailable("monotonic anchor must be enrolled from witness genesis")
        if authorize(key_id) is not True:
            raise QueueUnavailable("monotonic-anchor genesis authorization denied")
        raw = _sign_anchor(private_key, key_id, anchor_id, genesis_witness_receipt, None)
        verified = verify_anchor_receipt(
            raw,
            pinned_anchor_key=pinned_anchor,
            pinned_witness_key=pinned_witness_key,
            expected_anchor_id=anchor_id,
        )
        fd, staging_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".staging", dir=target.parent)
        staging = Path(staging_name)
        os.fchmod(fd, 0o600)
        os.close(fd)
        connection = None
        published = False
        try:
            connection = sqlite3.connect(staging, timeout=3, isolation_level=None)
            mode = connection.execute("PRAGMA journal_mode=DELETE").fetchone()[0]
            if str(mode).lower() != "delete":
                raise QueueUnavailable("monotonic-anchor database requires rollback-journal mode")
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute("BEGIN IMMEDIATE")
            cls._create_schema(connection)
            connection.execute(
                "INSERT INTO anchor_meta VALUES(1,?,?,?,?,?,?,?)",
                (
                    _SCHEMA_VERSION,
                    anchor_id,
                    key_id,
                    pinned_anchor.fingerprint_sha256,
                    pinned_witness_key.key_id,
                    pinned_witness_key.fingerprint_sha256,
                    verified.digest_sha256,
                ),
            )
            connection.execute(
                "INSERT INTO anchor_receipt VALUES(?,?,?,?,?)",
                (0, verified.digest_sha256, None, raw, time.time_ns()),
            )
            if authorize(key_id) is not True:
                raise QueueUnavailable("monotonic-anchor genesis authorization revoked")
            connection.commit()
            connection.close()
            connection = None
            cls._fsync_file_and_parent(staging)
            # Hard-link publication is atomic and cannot replace an existing anchor.
            try:
                os.link(staging, target, follow_symlinks=False)
            except FileExistsError as exc:
                raise QueueUnavailable("monotonic-anchor database already exists") from exc
            published = True
            staging.unlink()
            cls._fsync_file_and_parent(target)
        except BaseException:
            if connection is not None:
                try:
                    connection.rollback()
                finally:
                    connection.close()
            if not published:
                staging.unlink(missing_ok=True)
                Path(str(staging) + "-journal").unlink(missing_ok=True)
            raise
        return cls(
            target,
            anchor_id=anchor_id,
            private_key=private_key,
            pinned_witness_key=pinned_witness_key,
            authorize=authorize,
        )

    @classmethod
    def from_private_key_file(
        cls,
        path: str | Path,
        *,
        anchor_id: str,
        private_key_path: str | Path,
        pinned_witness_key: PinnedWitnessKey,
        authorize: Callable[[str], bool],
    ) -> SQLiteMonotonicAnchorStore:
        key_path = Path(private_key_path)
        if not key_path.is_absolute():
            raise ValueError("absolute monotonic-anchor private-key path required")
        try:
            parent = key_path.parent.lstat()
            info = key_path.lstat()
            if (
                not stat.S_ISDIR(parent.st_mode)
                or parent.st_uid != os.geteuid()
                or parent.st_mode & 0o077
                or key_path.parent.resolve(strict=True) != key_path.parent
                or not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or info.st_mode & 0o077
                or info.st_nlink != 1
                or info.st_size > 16384
            ):
                raise QueueUnavailable("monotonic-anchor private-key custody invalid")
            fd = os.open(key_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except OSError as exc:
            raise QueueUnavailable("monotonic-anchor private-key custody unavailable") from exc
        try:
            raw = os.read(fd, 16385)
        finally:
            os.close(fd)
        if not raw or len(raw) > 16384:
            raise QueueUnavailable("monotonic-anchor private-key size invalid")
        try:
            private_key = serialization.load_pem_private_key(raw, password=None)
        except (TypeError, ValueError) as exc:
            raise QueueUnavailable("monotonic-anchor private-key encoding invalid") from exc
        if not isinstance(private_key, Ed25519PrivateKey):
            raise QueueUnavailable("monotonic-anchor private key must be Ed25519")
        return cls(
            path,
            anchor_id=anchor_id,
            private_key=private_key,
            pinned_witness_key=pinned_witness_key,
            authorize=authorize,
        )

    @staticmethod
    def _create_schema(connection: sqlite3.Connection) -> None:
        connection.execute(
            "CREATE TABLE anchor_meta (singleton INTEGER PRIMARY KEY CHECK(singleton=1),"
            "schema_version INTEGER NOT NULL CHECK(schema_version=1),anchor_id TEXT NOT NULL,"
            "key_id TEXT NOT NULL,anchor_public_key_sha256 TEXT NOT NULL CHECK(length(anchor_public_key_sha256)=64),"
            "witness_key_id TEXT NOT NULL,witness_public_key_sha256 TEXT NOT NULL CHECK(length(witness_public_key_sha256)=64),"
            "genesis_digest_sha256 TEXT NOT NULL CHECK(length(genesis_digest_sha256)=64)) WITHOUT ROWID"
        )
        connection.execute(
            "CREATE TABLE anchor_receipt (sequence INTEGER PRIMARY KEY CHECK(sequence>=0),"
            "digest_sha256 TEXT NOT NULL UNIQUE CHECK(length(digest_sha256)=64),"
            "previous_digest_sha256 TEXT,receipt BLOB NOT NULL,created_ns INTEGER NOT NULL CHECK(created_ns>0)) WITHOUT ROWID"
        )
        for table, prefix in (("anchor_receipt", "anchor_receipt"), ("anchor_meta", "anchor_meta")):
            connection.execute(
                f"CREATE TRIGGER {prefix}_no_update BEFORE UPDATE ON {table} BEGIN SELECT RAISE(ABORT,'append-only anchor'); END"
            )
            connection.execute(
                f"CREATE TRIGGER {prefix}_no_delete BEFORE DELETE ON {table} BEGIN SELECT RAISE(ABORT,'append-only anchor'); END"
            )
        connection.execute(f"PRAGMA application_id={_APPLICATION_ID}")
        connection.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")

    @staticmethod
    def _check_parent(path: Path) -> None:
        try:
            parent = path.parent.lstat()
            resolved = path.parent.resolve(strict=True)
        except OSError as exc:
            raise QueueUnavailable("monotonic-anchor parent unavailable") from exc
        if (
            not stat.S_ISDIR(parent.st_mode)
            or parent.st_uid != os.geteuid()
            or parent.st_mode & 0o077
            or resolved != path.parent
        ):
            raise QueueUnavailable("monotonic-anchor parent custody invalid")

    def _check_path(self) -> None:
        self._check_parent(self.path)
        try:
            info = self.path.lstat()
        except OSError as exc:
            raise QueueUnavailable("monotonic-anchor database unavailable") from exc
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1:
            raise QueueUnavailable("monotonic-anchor database custody invalid")

    def _check_authority(self) -> None:
        if self.authorize(self.key_id) is not True:
            raise QueueUnavailable("monotonic-anchor service authorization denied")

    def _read_key_id(self) -> str:
        self._check_path()
        connection = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=3)
        try:
            row = connection.execute("SELECT key_id FROM anchor_meta WHERE singleton=1").fetchone()
        except sqlite3.Error as exc:
            raise QueueUnavailable("monotonic-anchor metadata unavailable") from exc
        finally:
            connection.close()
        if row is None or not isinstance(row[0], str) or _KEY_ID.fullmatch(row[0]) is None:
            raise QueueUnavailable("monotonic-anchor key identity invalid")
        return row[0]

    def _connect_readonly(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=3, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        return connection

    def _verify_chain(
        self, connection: sqlite3.Connection
    ) -> tuple[list[VerifiedAnchorReceipt], VerifiedAnchorReceipt]:
        if (
            connection.execute("PRAGMA application_id").fetchone()[0] != _APPLICATION_ID
            or connection.execute("PRAGMA user_version").fetchone()[0] != _SCHEMA_VERSION
        ):
            raise QueueUnavailable("monotonic-anchor database schema version mismatch")
        tables = {
            r[0]
            for r in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }
        if tables != {"anchor_meta", "anchor_receipt"}:
            raise QueueUnavailable("monotonic-anchor table inventory mismatch")
        definitions = {
            row[0]: "".join((row[1] or "").upper().split())
            for row in connection.execute(
                "SELECT name,sql FROM sqlite_master WHERE type='table' AND name IN ('anchor_meta','anchor_receipt')"
            )
        }
        meta_columns = [(r[1], r[2].upper(), r[3], r[5]) for r in connection.execute("PRAGMA table_info(anchor_meta)")]
        receipt_columns = [
            (r[1], r[2].upper(), r[3], r[5]) for r in connection.execute("PRAGMA table_info(anchor_receipt)")
        ]
        if (
            meta_columns
            != [
                ("singleton", "INTEGER", 1, 1),
                ("schema_version", "INTEGER", 1, 0),
                ("anchor_id", "TEXT", 1, 0),
                ("key_id", "TEXT", 1, 0),
                ("anchor_public_key_sha256", "TEXT", 1, 0),
                ("witness_key_id", "TEXT", 1, 0),
                ("witness_public_key_sha256", "TEXT", 1, 0),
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
            or "WITHOUTROWID" not in definitions.get("anchor_meta", "")
            or "WITHOUTROWID" not in definitions.get("anchor_receipt", "")
            or "CHECK(SINGLETON=1)" not in definitions.get("anchor_meta", "")
            or "CHECK(SCHEMA_VERSION=1)" not in definitions.get("anchor_meta", "")
            or "CHECK(LENGTH(ANCHOR_PUBLIC_KEY_SHA256)=64)" not in definitions.get("anchor_meta", "")
            or "CHECK(LENGTH(WITNESS_PUBLIC_KEY_SHA256)=64)" not in definitions.get("anchor_meta", "")
            or "CHECK(LENGTH(GENESIS_DIGEST_SHA256)=64)" not in definitions.get("anchor_meta", "")
            or "CHECK(SEQUENCE>=0)" not in definitions.get("anchor_receipt", "")
            or "UNIQUE" not in definitions.get("anchor_receipt", "")
            or "CHECK(LENGTH(DIGEST_SHA256)=64)" not in definitions.get("anchor_receipt", "")
            or "CHECK(CREATED_NS>0)" not in definitions.get("anchor_receipt", "")
            or connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%' LIMIT 1"
            ).fetchone()
            is not None
            or connection.execute("SELECT 1 FROM sqlite_master WHERE type='view' LIMIT 1").fetchone() is not None
        ):
            raise QueueUnavailable("monotonic-anchor table schema mismatch")
        triggers = {
            r[0]: "".join((r[1] or "").upper().split())
            for r in connection.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'")
        }
        expected_triggers = {
            "anchor_receipt_no_update",
            "anchor_receipt_no_delete",
            "anchor_meta_no_update",
            "anchor_meta_no_delete",
        }
        if set(triggers) != expected_triggers:
            raise QueueUnavailable("monotonic-anchor append-only trigger inventory mismatch")
        for name, definition in triggers.items():
            table = "ANCHOR_META" if name.startswith("anchor_meta") else "ANCHOR_RECEIPT"
            action = "BEFOREUPDATEON" if name.endswith("no_update") else "BEFOREDELETEON"
            if action + table not in definition or "RAISE(ABORT" not in definition:
                raise QueueUnavailable("monotonic-anchor append-only trigger definition mismatch")
        meta = connection.execute(
            "SELECT schema_version,anchor_id,key_id,anchor_public_key_sha256,witness_key_id,witness_public_key_sha256,genesis_digest_sha256 FROM anchor_meta WHERE singleton=1"
        ).fetchone()
        if (
            meta is None
            or tuple(meta[:6])
            != (
                _SCHEMA_VERSION,
                self.anchor_id,
                self.key_id,
                self.pinned_anchor_key.fingerprint_sha256,
                self.pinned_witness_key.key_id,
                self.pinned_witness_key.fingerprint_sha256,
            )
            or not isinstance(meta[6], str)
            or _HEX.fullmatch(meta[6]) is None
        ):
            raise QueueUnavailable("monotonic-anchor metadata identity mismatch")
        records: list[VerifiedAnchorReceipt] = []
        previous_anchor: VerifiedAnchorReceipt | None = None
        previous_witness: VerifiedWitnessReceipt | None = None
        for row in connection.execute(
            "SELECT sequence,digest_sha256,previous_digest_sha256,receipt,created_ns FROM anchor_receipt ORDER BY sequence"
        ):
            sequence, digest, previous_digest, raw, created_ns = row
            if (
                type(sequence) is not int
                or sequence != len(records)
                or type(raw) is not bytes
                or type(created_ns) is not int
                or created_ns <= 0
            ):
                raise QueueUnavailable("monotonic-anchor log sequence or record invalid")
            verified = verify_anchor_receipt(
                raw,
                pinned_anchor_key=self.pinned_anchor_key,
                pinned_witness_key=self.pinned_witness_key,
                expected_anchor_id=self.anchor_id,
            )
            if verified.sequence != sequence or verified.digest_sha256 != digest:
                raise QueueUnavailable("monotonic-anchor stored digest or sequence mismatch")
            if previous_anchor is None:
                if previous_digest is not None or verified.previous_anchor_sha256 is not None or digest != meta[6]:
                    raise QueueUnavailable("monotonic-anchor genesis link invalid")
                if verified.witness.payload["previous_receipt_sha256"] is not None:
                    raise QueueUnavailable("monotonic-anchor witness genesis invalid")
            else:
                if (
                    previous_digest != previous_anchor.digest_sha256
                    or verified.previous_anchor_sha256 != previous_anchor.digest_sha256
                ):
                    raise QueueUnavailable("monotonic-anchor receipt chain fork or gap")
                _validate_successor(previous_witness, verified.witness.payload)
            previous_anchor = verified
            previous_witness = verified.witness
            records.append(verified)
        if not records:
            raise QueueUnavailable("monotonic-anchor receipt log empty")
        return records, records[-1]

    def read_latest(self) -> bytes | None:
        self._check_authority()
        self._check_path()
        connection = self._connect_readonly()
        try:
            connection.execute("BEGIN")
            _, latest = self._verify_chain(connection)
            self._check_authority()
            connection.commit()
            return latest.raw
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def read_history_after(self, *, expected_sequence: int, expected_witness_receipt_sha256: str) -> tuple[bytes, ...]:
        if (
            type(expected_sequence) is not int
            or expected_sequence < 0
            or not isinstance(expected_witness_receipt_sha256, str)
            or _HEX.fullmatch(expected_witness_receipt_sha256) is None
        ):
            raise ValueError("invalid monotonic-anchor history cursor")
        self._check_authority()
        connection = self._connect_readonly()
        try:
            connection.execute("BEGIN")
            records, _ = self._verify_chain(connection)
            if (
                expected_sequence >= len(records)
                or records[expected_sequence].witness.digest_sha256 != expected_witness_receipt_sha256
            ):
                raise QueueUnavailable("local witness head is not an ancestor of external anchor")
            if len(records) - expected_sequence - 1 > _MAX_HISTORY:
                raise QueueUnavailable("monotonic-anchor recovery history exceeds configured bound")
            result = tuple(record.raw for record in records[expected_sequence:])
            self._check_authority()
            connection.commit()
            return result
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def read_all_history(self) -> tuple[bytes, ...]:
        """Return the bounded, fully verified local anchor chain for TPM reconciliation."""
        self._check_authority()
        connection = self._connect_readonly()
        try:
            connection.execute("BEGIN")
            records, _ = self._verify_chain(connection)
            if len(records) - 1 > _MAX_HISTORY:
                raise QueueUnavailable("monotonic-anchor history exceeds configured bound")
            result = tuple(record.raw for record in records)
            self._check_authority()
            connection.commit()
            return result
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def compare_and_swap(self, *, expected_sequence: int, expected_anchor_sha256: str, witness_receipt: bytes) -> bytes:
        if (
            type(expected_sequence) is not int
            or expected_sequence < 0
            or not isinstance(expected_anchor_sha256, str)
            or _HEX.fullmatch(expected_anchor_sha256) is None
            or type(witness_receipt) is not bytes
        ):
            raise ValueError("invalid monotonic-anchor CAS request")
        self._check_authority()
        self._check_path()
        connection = sqlite3.connect(self.path, timeout=3, isolation_level=None)
        try:
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute("BEGIN IMMEDIATE")
            connection.row_factory = sqlite3.Row
            records, current = self._verify_chain(connection)
            if current.sequence != expected_sequence or not hmac.compare_digest(
                current.digest_sha256, expected_anchor_sha256
            ):
                raise QueueUnavailable("monotonic-anchor CAS conflict")
            candidate_witness = verify_signed_receipt(witness_receipt, pinned_key=self.pinned_witness_key)
            _validate_successor(current.witness, candidate_witness.payload)
            raw = _sign_anchor(self.private_key, self.key_id, self.anchor_id, witness_receipt, current.digest_sha256)
            verified = verify_anchor_receipt(
                raw,
                pinned_anchor_key=self.pinned_anchor_key,
                pinned_witness_key=self.pinned_witness_key,
                expected_anchor_id=self.anchor_id,
            )
            connection.execute(
                "INSERT INTO anchor_receipt VALUES(?,?,?,?,?)",
                (
                    verified.sequence,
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
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        dfd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)


def create_anchor_app(
    store: SQLiteMonotonicAnchorStore,
    *,
    authorize_request: Callable[[Request], bool],
) -> FastAPI:
    """Build the separately deployed anchor API; caller must enforce mTLS identity."""
    if not callable(authorize_request):
        raise ValueError("explicit anchor client authorization callback required")
    app = FastAPI(title="AssistX Monotonic Anchor", docs_url=None, redoc_url=None, openapi_url=None)

    def authorize(request: Request) -> None:
        try:
            allowed = authorize_request(request)
        except Exception:
            allowed = False
        if allowed is not True:
            raise HTTPException(status_code=403, detail="anchor client authorization denied")

    @app.get("/v1/anchors/{anchor_id}/head")
    def read_head(anchor_id: str, request: Request):
        authorize(request)
        if anchor_id != store.anchor_id:
            raise HTTPException(status_code=404, detail="anchor not found")
        raw = store.read_latest()
        if raw is None:
            raise HTTPException(status_code=404, detail="anchor not initialized")
        return {"receipt_b64": _b64(raw)}

    @app.get("/v1/anchors/{anchor_id}/history")
    def read_history(
        anchor_id: str,
        request: Request,
        after_sequence: int,
        after_witness_digest: str,
        limit: int = _MAX_HISTORY_PAGE,
    ):
        authorize(request)
        if anchor_id != store.anchor_id:
            raise HTTPException(status_code=404, detail="anchor not found")
        if type(limit) is not int or not 1 <= limit <= _MAX_HISTORY_PAGE:
            raise HTTPException(status_code=400, detail="anchor history page limit invalid")
        try:
            records = store.read_history_after(
                expected_sequence=after_sequence,
                expected_witness_receipt_sha256=after_witness_digest,
            )
        except (QueueUnavailable, ValueError) as exc:
            raise HTTPException(status_code=409, detail="anchor history cursor rejected") from exc
        return {"records_b64": [_b64(record) for record in records[: limit + 1]]}

    @app.post("/v1/anchors/{anchor_id}/compare-and-swap")
    async def compare_and_swap(anchor_id: str, request: Request):
        authorize(request)
        if anchor_id != store.anchor_id:
            raise HTTPException(status_code=404, detail="anchor not found")
        raw_body = await request.body()
        if len(raw_body) > _MAX_RECORD:
            raise HTTPException(status_code=413, detail="anchor request too large")
        try:
            body = _decode_json(raw_body)
        except QueueUnavailable as exc:
            raise HTTPException(status_code=400, detail="anchor CAS JSON invalid") from exc
        if not isinstance(body, dict) or set(body) != {
            "expected_sequence",
            "expected_anchor_sha256",
            "witness_receipt_b64",
        }:
            raise HTTPException(status_code=400, detail="anchor CAS schema mismatch")
        try:
            witness_raw = _unb64(body["witness_receipt_b64"])
            raw = store.compare_and_swap(
                expected_sequence=body["expected_sequence"],
                expected_anchor_sha256=body["expected_anchor_sha256"],
                witness_receipt=witness_raw,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="anchor CAS request invalid") from exc
        except QueueUnavailable as exc:
            raise HTTPException(status_code=409, detail="anchor CAS conflict or verification failure") from exc
        return {"receipt_b64": _b64(raw)}

    return app


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _validate_tls_file(path: str | Path, *, private: bool) -> Path:
    value = Path(path)
    if not value.is_absolute():
        raise ValueError("absolute TLS credential path required")
    try:
        parent = value.parent.lstat()
        info = value.lstat()
    except OSError as exc:
        raise QueueUnavailable("TLS credential unavailable") from exc
    if (
        not stat.S_ISDIR(parent.st_mode)
        or value.parent.resolve(strict=True) != value.parent
        or not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or (private and (info.st_uid != os.geteuid() or info.st_mode & 0o077))
    ):
        raise QueueUnavailable("TLS credential custody invalid")
    return value


class HTTPSMonotonicAnchorClient:
    """mTLS-only client for a separately hosted monotonic-anchor service."""

    def __init__(
        self,
        base_url: str,
        *,
        anchor_id: str,
        pinned_anchor_key: PinnedAnchorKey,
        pinned_witness_key: PinnedWitnessKey,
        ca_file: str | Path,
        client_cert: str | Path,
        client_key: str | Path,
        timeout: float = 5.0,
        opener: Any | None = None,
    ) -> None:
        parsed = urllib.parse.urlsplit(base_url)
        try:
            port = parsed.port
        except ValueError as exc:
            raise ValueError("invalid HTTPS monotonic-anchor port") from exc
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or parsed.path not in ("", "/")
            or (port is not None and not 1 <= port <= 65535)
            or not isinstance(anchor_id, str)
            or _ANCHOR_ID.fullmatch(anchor_id) is None
            or type(timeout) not in (int, float)
            or not 0 < timeout <= 30
        ):
            raise ValueError("invalid HTTPS monotonic-anchor client configuration")
        self.base_url = f"https://{parsed.netloc}"
        self.anchor_id = anchor_id
        self.pinned_anchor_key = pinned_anchor_key
        self.pinned_witness_key = pinned_witness_key
        self.timeout = float(timeout)
        if opener is None:
            ca_path = _validate_tls_file(ca_file, private=False)
            cert_path = _validate_tls_file(client_cert, private=False)
            key_path = _validate_tls_file(client_key, private=True)
            context = ssl.create_default_context(cafile=str(ca_path))
            context.check_hostname = True
            context.verify_mode = ssl.CERT_REQUIRED
            context.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({}),
                urllib.request.HTTPSHandler(context=context),
                _NoRedirect(),
            )
        self._opener = opener

    def _request(
        self, method: str, path: str, body: Mapping[str, Any] | None = None, *, missing_ok: bool = False
    ) -> dict[str, Any] | None:
        data = None if body is None else _canonical(dict(body))
        if data is not None and len(data) > _MAX_RECORD:
            raise QueueUnavailable("monotonic-anchor request too large")
        request = urllib.request.Request(
            self.base_url + path,
            data=data,
            method=method,
            headers={
                "Accept": "application/json",
                "Accept-Encoding": "identity",
                **({"Content-Type": "application/json"} if data is not None else {}),
            },
        )
        try:
            response = self._opener.open(request, timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            if missing_ok and exc.code == 404:
                return None
            if exc.code == 409:
                raise QueueUnavailable("external monotonic-anchor conflict") from exc
            raise QueueUnavailable("external monotonic-anchor request rejected") from exc
        except Exception as exc:
            raise QueueUnavailable("external monotonic-anchor unavailable") from exc
        try:
            status = getattr(response, "status", response.getcode())
            headers = response.headers
            if (
                status != 200
                or headers.get("Content-Encoding", "identity").lower() != "identity"
                or headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json"
            ):
                raise QueueUnavailable("external monotonic-anchor response headers invalid")
            length = headers.get("Content-Length")
            if length is not None and (not length.isascii() or not length.isdigit() or int(length) > _MAX_RECORD):
                raise QueueUnavailable("external monotonic-anchor response length invalid")
            raw = response.read(_MAX_RECORD + 1)
            if len(raw) > _MAX_RECORD or (length is not None and len(raw) != int(length)):
                raise QueueUnavailable("external monotonic-anchor response size invalid")
            value = _decode_json(raw)
            if not isinstance(value, dict):
                raise QueueUnavailable("external monotonic-anchor response schema invalid")
            return value
        finally:
            response.close()

    def _verify(self, raw: bytes) -> VerifiedAnchorReceipt:
        return verify_anchor_receipt(
            raw,
            pinned_anchor_key=self.pinned_anchor_key,
            pinned_witness_key=self.pinned_witness_key,
            expected_anchor_id=self.anchor_id,
        )

    def read_latest(self) -> bytes | None:
        path = f"/v1/anchors/{self.anchor_id}/head"
        value = self._request("GET", path, missing_ok=True)
        if value is None:
            return None
        if set(value) != {"receipt_b64"}:
            raise QueueUnavailable("external monotonic-anchor head schema invalid")
        raw = _unb64(value["receipt_b64"])
        self._verify(raw)
        return raw

    def read_history_after(self, *, expected_sequence: int, expected_witness_receipt_sha256: str) -> tuple[bytes, ...]:
        if (
            type(expected_sequence) is not int
            or expected_sequence < 0
            or not isinstance(expected_witness_receipt_sha256, str)
            or _HEX.fullmatch(expected_witness_receipt_sha256) is None
        ):
            raise ValueError("invalid monotonic-anchor history cursor")
        cursor_sequence = expected_sequence
        cursor_witness_digest = expected_witness_receipt_sha256
        prior_anchor: VerifiedAnchorReceipt | None = None
        complete: list[bytes] = []
        while len(complete) <= _MAX_HISTORY + 1:
            query = urllib.parse.urlencode(
                {
                    "after_sequence": str(cursor_sequence),
                    "after_witness_digest": cursor_witness_digest,
                    "limit": str(_MAX_HISTORY_PAGE),
                }
            )
            path = f"/v1/anchors/{self.anchor_id}/history?{query}"
            value = self._request("GET", path)
            if (
                value is None
                or set(value) != {"records_b64"}
                or not isinstance(value["records_b64"], list)
                or len(value["records_b64"]) not in (1, 2)
            ):
                raise QueueUnavailable("external monotonic-anchor history schema invalid")
            page = tuple(_unb64(item) for item in value["records_b64"])
            base = self._verify(page[0])
            if base.sequence != cursor_sequence or base.witness.digest_sha256 != cursor_witness_digest:
                raise QueueUnavailable("external monotonic-anchor history base mismatch")
            if prior_anchor is not None and base.digest_sha256 != prior_anchor.digest_sha256:
                raise QueueUnavailable("external monotonic-anchor history page fork")
            if not complete:
                complete.append(page[0])
            if len(page) == 1:
                return tuple(complete)
            next_record = self._verify(page[1])
            if next_record.sequence != base.sequence + 1 or next_record.previous_anchor_sha256 != base.digest_sha256:
                raise QueueUnavailable("external monotonic-anchor history chain gap")
            _validate_successor(base.witness, next_record.witness.payload)
            complete.append(page[1])
            if len(complete) > _MAX_HISTORY + 1:
                raise QueueUnavailable("external monotonic-anchor recovery history exceeds configured bound")
            cursor_sequence = next_record.sequence
            cursor_witness_digest = next_record.witness.digest_sha256
            prior_anchor = next_record
        raise QueueUnavailable("external monotonic-anchor recovery history exceeds configured bound")

    def compare_and_swap(self, *, expected_sequence: int, expected_anchor_sha256: str, witness_receipt: bytes) -> bytes:
        path = f"/v1/anchors/{self.anchor_id}/compare-and-swap"
        value = self._request(
            "POST",
            path,
            {
                "expected_sequence": expected_sequence,
                "expected_anchor_sha256": expected_anchor_sha256,
                "witness_receipt_b64": _b64(witness_receipt),
            },
        )
        if value is None or set(value) != {"receipt_b64"}:
            raise QueueUnavailable("external monotonic-anchor CAS response schema invalid")
        raw = _unb64(value["receipt_b64"])
        verified = self._verify(raw)
        witness = verify_signed_receipt(witness_receipt, pinned_key=self.pinned_witness_key)
        if (
            verified.sequence != expected_sequence + 1
            or verified.previous_anchor_sha256 != expected_anchor_sha256
            or verified.witness.digest_sha256 != witness.digest_sha256
        ):
            raise QueueUnavailable("external monotonic-anchor CAS response mismatch")
        return raw


class ExternallyAnchoredMonotonicWitness:
    """Anchor-first CAS wrapper with forward recovery from any older local backup."""

    def __init__(
        self,
        backend: Any,
        *,
        anchor: MonotonicAnchor,
        pinned_anchor_key: PinnedAnchorKey,
        pinned_witness_key: PinnedWitnessKey,
    ) -> None:
        if not isinstance(anchor.anchor_id, str) or _ANCHOR_ID.fullmatch(anchor.anchor_id) is None:
            raise ValueError("invalid configured monotonic-anchor identity")
        self._backend = backend
        self._anchor = anchor
        self._anchor_key = pinned_anchor_key
        self._witness_key = pinned_witness_key

    def _verify_anchor(self, raw: bytes) -> VerifiedAnchorReceipt:
        return verify_anchor_receipt(
            raw,
            pinned_anchor_key=self._anchor_key,
            pinned_witness_key=self._witness_key,
            expected_anchor_id=self._anchor.anchor_id,
        )

    def read_latest(self) -> bytes | None:
        for _attempt in range(3):
            local_raw = self._backend.read_latest()
            if local_raw is None:
                raise QueueUnavailable("local witness genesis is not enrolled")
            local = verify_signed_receipt(local_raw, pinned_key=self._witness_key)
            anchor_raw = self._anchor.read_latest()
            if anchor_raw is None:
                raise QueueUnavailable("external monotonic anchor is not enrolled")
            anchored = self._verify_anchor(anchor_raw)
            if anchored.sequence < local.payload["sequence"]:
                raise QueueUnavailable("local witness is ahead of external monotonic anchor")
            if anchored.sequence == local.payload["sequence"]:
                if not hmac.compare_digest(anchored.witness.digest_sha256, local.digest_sha256):
                    raise QueueUnavailable("local witness conflicts with external monotonic anchor")
                return local.raw
            history = self._anchor.read_history_after(
                expected_sequence=local.payload["sequence"],
                expected_witness_receipt_sha256=local.digest_sha256,
            )
            if not history:
                raise QueueUnavailable("external monotonic-anchor recovery history is empty")
            base = self._verify_anchor(history[0])
            if base.sequence != local.payload["sequence"] or base.witness.digest_sha256 != local.digest_sha256:
                raise QueueUnavailable("external monotonic-anchor recovery base mismatch")
            previous_anchor = base
            previous = local
            for anchor_receipt_raw in history[1:]:
                record = self._verify_anchor(anchor_receipt_raw)
                if (
                    record.sequence != previous.payload["sequence"] + 1
                    or record.previous_anchor_sha256 != previous_anchor.digest_sha256
                    or record.witness.payload["previous_receipt_sha256"] != previous.digest_sha256
                ):
                    raise QueueUnavailable("external monotonic-anchor recovery chain mismatch")
                self._backend._append_anchored_receipt(
                    expected_sequence=previous.payload["sequence"],
                    expected_receipt_sha256=previous.digest_sha256,
                    receipt_raw=record.witness.raw,
                )
                previous_anchor = record
                previous = record.witness
            fresh_raw = self._anchor.read_latest()
            if fresh_raw is None:
                raise QueueUnavailable("external monotonic anchor disappeared during recovery")
            fresh = self._verify_anchor(fresh_raw)
            if fresh.witness.digest_sha256 == previous.digest_sha256:
                return previous.raw
            # The anchor advanced while history was being replayed; loop from the
            # now-recovered local head and fetch the next bounded history segment.
        raise QueueUnavailable("external monotonic anchor kept advancing during recovery")

    def compare_and_swap(
        self, *, expected_sequence: int, expected_receipt_sha256: str, payload: Mapping[str, Any]
    ) -> bytes:
        current_raw = self.read_latest()
        current = verify_signed_receipt(current_raw, pinned_key=self._witness_key)
        if current.payload["sequence"] != expected_sequence or not hmac.compare_digest(
            current.digest_sha256, expected_receipt_sha256
        ):
            raise QueueUnavailable("externally anchored witness predecessor changed")
        anchor_raw = self._anchor.read_latest()
        if anchor_raw is None:
            raise QueueUnavailable("external monotonic anchor unavailable")
        anchor_current = self._verify_anchor(anchor_raw)
        if anchor_current.witness.digest_sha256 != current.digest_sha256:
            raise QueueUnavailable("external monotonic anchor head changed before CAS")
        candidate = _validate_successor(current, dict(payload))
        witness_raw = self._backend._prepare_successor_receipt(
            expected_sequence=expected_sequence,
            expected_receipt_sha256=expected_receipt_sha256,
            payload=candidate,
        )
        anchor_next_raw = self._anchor.compare_and_swap(
            expected_sequence=anchor_current.sequence,
            expected_anchor_sha256=anchor_current.digest_sha256,
            witness_receipt=witness_raw,
        )
        anchor_next = self._verify_anchor(anchor_next_raw)
        if (
            anchor_next.sequence != expected_sequence + 1
            or anchor_next.previous_anchor_sha256 != anchor_current.digest_sha256
            or anchor_next.witness.digest_sha256 != _sha(witness_raw)
        ):
            raise QueueUnavailable("external monotonic anchor returned a mismatched successor")
        self._backend._append_anchored_receipt(
            expected_sequence=expected_sequence,
            expected_receipt_sha256=expected_receipt_sha256,
            receipt_raw=witness_raw,
        )
        return witness_raw
