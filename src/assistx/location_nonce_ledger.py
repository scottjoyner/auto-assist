"""Explicitly provisioned single-host replay authority for signed location requests.

No automatic database creation, no raw owner/device/nonce strings, no evidence,
no network storage. A trusted installer must pin the returned ledger UUID
outside this database. SQLite locking is required on a local filesystem.
Restoring a prior database snapshot cannot guarantee replay protection.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import sqlite3
import stat
from contextlib import closing
from uuid import UUID, uuid4

WINDOW_MS = 30_000
MAX_NONCES = 4096
SCHEMA_VERSION = 1


class LocationNonceLedger:
    def __init__(self, path: Path, expected_id: UUID):
        self.path = Path(path).absolute()
        self.expected_id = UUID(str(expected_id))

    @staticmethod
    def _private_directory(path: Path) -> None:
        info = path.parent.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) & 0o077):
            raise ValueError("nonce ledger requires an installer-owned private directory")

    def _connect(self) -> sqlite3.Connection:
        self._private_directory(self.path)
        info = self.path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) & 0o077):
            raise ValueError("invalid nonce ledger file")
        # Never create or silently replace a missing/corrupt authority.
        conn = sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=0.25,
                               isolation_level=None)
        try:
            conn.execute("PRAGMA trusted_schema=OFF")
            conn.execute("PRAGMA synchronous=FULL")
            if conn.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
                raise ValueError("unexpected nonce ledger journal mode")
            return conn
        except BaseException:
            conn.close()
            raise

    @classmethod
    def provision(cls, path: Path) -> "LocationNonceLedger":
        """Operator-only, exclusive creation; never an HTTP request path."""
        path = Path(path).absolute()
        cls._private_directory(path)
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
        os.close(fd)
        ledger = cls(path, uuid4())
        with closing(ledger._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("CREATE TABLE ledger_meta (singleton INTEGER PRIMARY KEY CHECK(singleton=1), "
                         "version INTEGER NOT NULL, ledger_id TEXT NOT NULL, high_water_ms INTEGER NOT NULL)")
            conn.execute("INSERT INTO ledger_meta VALUES (1, ?, ?, 0)", (SCHEMA_VERSION, str(ledger.expected_id)))
            conn.execute("CREATE TABLE consumed (identity BLOB PRIMARY KEY CHECK(length(identity)=32), "
                         "expires_ms INTEGER NOT NULL) WITHOUT ROWID")
            conn.execute("CREATE INDEX consumed_expiry ON consumed(expires_ms)")
            conn.commit()
        # Preserve failed provisioning artifacts rather than auto-replacing
        # an unknown database. Pin UUID only after successful durable creation.
        fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        return ledger

    def consume(self, owner: str, handle: str, nonce: str, *, timestamp_ms: int, clock_ms) -> bool:
        # The verifier validates exact handle/nonce formats and HMAC before
        # this point. Length framing avoids ambiguous identity concatenation.
        if not all(isinstance(x, str) and 0 < len(x.encode()) <= 1024 for x in (owner, handle, nonce)):
            return False
        try:
            digest = hashlib.sha256()
            for value in (owner, handle, nonce):
                raw = value.encode()
                digest.update(len(raw).to_bytes(4, "big"))
                digest.update(raw)
            identity = digest.digest()
            with closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                now = clock_ms()
                if (type(now) is not int or type(timestamp_ms) is not int
                        or not 0 <= timestamp_ms <= now <= 9_007_199_254_740_991 - WINDOW_MS
                        or now - timestamp_ms > WINDOW_MS):
                    return False
                meta = conn.execute("SELECT version, ledger_id, high_water_ms FROM ledger_meta WHERE singleton=1").fetchone()
                if (meta is None or meta[:2] != (SCHEMA_VERSION, str(self.expected_id))
                        or type(meta[2]) is not int or not 0 <= meta[2] <= now):
                    return False
                # Retain nonce through its last admissible millisecond.
                conn.execute("DELETE FROM consumed WHERE expires_ms < ?", (now,))
                if conn.execute("SELECT 1 FROM consumed WHERE identity=?", (identity,)).fetchone():
                    return False
                if conn.execute("SELECT count(*) FROM consumed").fetchone()[0] >= MAX_NONCES:
                    return False
                conn.execute("INSERT INTO consumed VALUES (?, ?)", (identity, timestamp_ms + WINDOW_MS))
                conn.execute("UPDATE ledger_meta SET high_water_ms=? WHERE singleton=1", (now,))
                conn.commit()
                # Only a committed nonce grants authority. A crash after this
                # point may consume a request without executing it; no retry
                # of the same signed nonce is permitted.
                return True
        except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError):
            return False
