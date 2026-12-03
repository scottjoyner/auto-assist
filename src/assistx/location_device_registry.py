"""Installer-only location device credentials; no public enrollment route.

Local single-host private SQLite. HMAC keys are stored in the protected file,
not encrypted by this module. Protect backups and disk separately. Pin the
registry UUID outside the file. A restored older registry can resurrect a
credential; a separate rollback fence is required for production.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import secrets
import sqlite3
from uuid import UUID, uuid4

from .location_nonce_ledger import LocationNonceLedger

MAX_DEVICES = 256
MAX_LIFETIME_MS = 90 * 86400 * 1000
MAX_TIME = 9_007_199_254_740_991


@dataclass(frozen=True)
class DeviceGrant:
    handle: str
    revision: str
    expires_ms: int
    key: bytes = field(repr=False)


class LocationDeviceRegistry:
    def __init__(self, path: Path, expected_id: UUID):
        self.path = Path(path).absolute()
        self.expected_id = UUID(str(expected_id))
        # Reuse the same private-file, local SQLite, no-create connection
        # policy as the replay authority; registry schema is independent.
        self._storage = LocationNonceLedger(self.path, self.expected_id)

    @classmethod
    def provision(cls, path: Path) -> "LocationDeviceRegistry":
        path = Path(path).absolute()
        LocationNonceLedger._private_directory(path)
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
        os.close(fd)
        registry = cls(path, uuid4())
        with closing(registry._storage._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("CREATE TABLE device_registry_meta (singleton INTEGER PRIMARY KEY CHECK(singleton=1), "
                         "version INTEGER NOT NULL, registry_id TEXT NOT NULL)")
            conn.execute("INSERT INTO device_registry_meta VALUES (1, 1, ?)", (str(registry.expected_id),))
            conn.execute("CREATE TABLE devices (handle TEXT PRIMARY KEY, owner TEXT NOT NULL, "
                         "revision TEXT NOT NULL, key BLOB, expires_ms INTEGER NOT NULL, revoked INTEGER NOT NULL "
                         "CHECK(revoked IN (0,1)), CHECK((revoked=1 AND key IS NULL) OR "
                         "(revoked=0 AND key IS NOT NULL AND length(key)=32))) WITHOUT ROWID")
            conn.commit()
        fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        return registry

    def _begin(self, conn):
        conn.execute("BEGIN IMMEDIATE")
        meta = conn.execute("SELECT version, registry_id FROM device_registry_meta WHERE singleton=1").fetchone()
        if meta != (1, str(self.expected_id)):
            raise ValueError("device registry identity mismatch")

    @staticmethod
    def _owner(owner):
        if (not isinstance(owner, str) or not 1 <= len(owner) <= 320
                or owner != owner.strip().lower()
                or any(ord(c) < 33 or ord(c) > 126 for c in owner)):
            raise ValueError("invalid authenticated owner")
        return owner

    @staticmethod
    def _lifetime(now_ms, expires_ms):
        if (type(now_ms) is not int or type(expires_ms) is not int
                or not 0 <= now_ms < expires_ms <= MAX_TIME
                or expires_ms - now_ms > MAX_LIFETIME_MS):
            raise ValueError("invalid credential lifetime")

    @staticmethod
    def _handle(handle):
        if not isinstance(handle, str) or not re.fullmatch(r"device:v1:[0-9a-f]{32}", handle):
            raise ValueError("invalid device handle")
        return handle

    def enroll(self, owner: str, *, now_ms: int, expires_ms: int) -> DeviceGrant:
        self._owner(owner)
        self._lifetime(now_ms, expires_ms)
        grant = DeviceGrant("device:v1:" + uuid4().hex, uuid4().hex, expires_ms, secrets.token_bytes(32))
        with closing(self._storage._connect()) as conn:
            self._begin(conn)
            if conn.execute("SELECT count(*) FROM devices").fetchone()[0] >= MAX_DEVICES:
                raise ValueError("device registry capacity reached")
            conn.execute("INSERT INTO devices VALUES (?, ?, ?, ?, ?, 0)",
                         (grant.handle, owner, grant.revision, grant.key, grant.expires_ms))
            conn.commit()
        return grant

    def rotate(self, owner: str, handle: str, *, expected_revision: str,
               now_ms: int, expires_ms: int) -> DeviceGrant:
        self._owner(owner)
        self._handle(handle)
        self._lifetime(now_ms, expires_ms)
        grant = DeviceGrant(handle, uuid4().hex, expires_ms, secrets.token_bytes(32))
        with closing(self._storage._connect()) as conn:
            self._begin(conn)
            changed = conn.execute("UPDATE devices SET revision=?, key=?, expires_ms=? "
                                   "WHERE owner=? AND handle=? AND revision=? AND revoked=0",
                                   (grant.revision, grant.key, expires_ms, owner, handle, expected_revision))
            if changed.rowcount != 1:
                raise ValueError("device unavailable or revision changed")
            conn.commit()
        return grant

    def revoke(self, owner: str, handle: str, *, expected_revision: str) -> None:
        self._owner(owner)
        self._handle(handle)
        with closing(self._storage._connect()) as conn:
            self._begin(conn)
            changed = conn.execute("UPDATE devices SET revoked=1, key=NULL, revision=? "
                                   "WHERE owner=? AND handle=? AND revision=? AND revoked=0",
                                   (uuid4().hex, owner, handle, expected_revision))
            if changed.rowcount != 1:
                raise ValueError("device unavailable or revision changed")
            conn.commit()

    def authorize(self, owner: str, handle: str, *, clock_ms, check) -> bool:
        """Serialize credential validation and nonce commit with revocation.

        Trusted callback only, not a user-supplied function. No inference runs
        while this transaction is held. A request already authorized before
        revocation may execute; revocation is not hard cancellation.
        """
        try:
            self._owner(owner)
            self._handle(handle)
            with closing(self._storage._connect()) as conn:
                self._begin(conn)
                row = conn.execute("SELECT key, expires_ms FROM devices WHERE owner=? AND handle=? AND revoked=0",
                                   (owner, handle)).fetchone()
                now = clock_ms()
                if (row is None or not isinstance(row[0], bytes) or len(row[0]) != 32
                        or type(now) is not int or not 0 <= now < row[1] <= MAX_TIME):
                    return False
                accepted = check(row[0]) is True
                # Expiry may have elapsed while acquiring the nonce lock.
                return accepted and now <= clock_ms() < row[1]
        except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError):
            return False
