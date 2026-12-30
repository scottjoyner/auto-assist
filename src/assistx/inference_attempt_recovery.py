"""Pre-CAS recovery capsules and non-overwriting, witness-bound candidate export.

Capsules are local private data, not an independent backup or authority. Never
promote a recovered candidate without exclusive custody and a fresh witness
check. This module never modifies the original database during recovery.
"""
from __future__ import annotations

import os
import secrets
import sqlite3
import stat
from contextlib import closing, contextmanager
from pathlib import Path

from .inference_attempt_ledger import AttemptDenied
from .inference_attempt_witness import WitnessedAttemptLedger, state_root

MAX_CAPSULE_BYTES = 64 * 1024 * 1024


@contextmanager
def _private_directory(path: Path):
    if not path.is_absolute():
        raise AttemptDenied("absolute_private_directory_required")
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise AttemptDenied("recovery_directory_custody_invalid")
        yield fd
    finally:
        os.close(fd)


def _read(fd: int, name: str) -> bytes:
    file_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    try:
        info = os.fstat(file_fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_mode & 0o077 or info.st_nlink != 1
                or not 0 < info.st_size <= MAX_CAPSULE_BYTES):
            raise AttemptDenied("recovery_capsule_custody_invalid")
        with os.fdopen(os.dup(file_fd), "rb") as handle:
            raw = handle.read(MAX_CAPSULE_BYTES + 1)
        if len(raw) != info.st_size:
            raise AttemptDenied("recovery_capsule_size_changed")
        os.fsync(file_fd)
        return raw
    finally:
        os.close(file_fd)


def _validate(raw: bytes, authority_id: str, root: str) -> None:
    if not 0 < len(raw) <= MAX_CAPSULE_BYTES:
        raise AttemptDenied("recovery_capsule_size_invalid")
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.deserialize(raw)
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute("PRAGMA query_only=ON")
        if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise AttemptDenied("recovery_capsule_integrity_invalid")
        if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise AttemptDenied("recovery_capsule_foreign_key_invalid")
        if conn.execute("SELECT identity FROM authority WHERE id=1").fetchone() != (authority_id,):
            raise AttemptDenied("recovery_capsule_authority_mismatch")
        if state_root(conn) != root:
            raise AttemptDenied("recovery_capsule_root_mismatch")


def _publish(fd: int, name: str, raw: bytes) -> None:
    """Publish only a new regular file and make its directory entry durable."""
    temp = ".staging-" + secrets.token_hex(24)
    out = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                  0o600, dir_fd=fd)
    try:
        with os.fdopen(out, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(temp, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
    finally:
        os.unlink(temp, dir_fd=fd)
        os.fsync(fd)


class RecoverableWitnessedAttemptLedger(WitnessedAttemptLedger):
    """Stage the exact successor before CAS; explicitly export only a witnessed root."""

    def __init__(self, path, authority_id, verifier, *, witness, witness_key,
                 capsule_directory: Path):
        super().__init__(path, authority_id, verifier, witness=witness, witness_key=witness_key)
        self._capsules = capsule_directory

    @staticmethod
    def _name(generation: int, root: str) -> str:
        return f"{generation}-{root}.sqlite"

    def _stage_successor(self, conn, generation: int, root: str) -> None:
        try:
            if conn.execute("PRAGMA journal_mode").fetchone() != ("delete",):
                raise AttemptDenied("recovery_requires_delete_journal")
            page_count = conn.execute("PRAGMA page_count").fetchone()[0]
            page_size = conn.execute("PRAGMA page_size").fetchone()[0]
            if not 0 < page_count * page_size <= MAX_CAPSULE_BYTES:
                raise AttemptDenied("recovery_capsule_size_invalid")
            raw = conn.serialize()
            _validate(raw, self.authority_id, root)
            name = self._name(generation, root)
            with _private_directory(self._capsules) as fd:
                try:
                    _publish(fd, name, raw)
                except FileExistsError:
                    _validate(_read(fd, name), self.authority_id, root)
                    os.fsync(fd)
        except (OSError, sqlite3.Error, ValueError) as exc:
            raise AttemptDenied("recovery_capsule_staging_failed") from exc

    def _fresh_statement(self):
        nonce = secrets.token_hex(32)
        statement = self._witness.read(self.authority_id, nonce)
        self._verify(statement, nonce)
        return statement

    def export_candidate(self, destination: Path) -> tuple[int, str]:
        """Export a new DB, never activate it or overwrite existing evidence."""
        try:
            if destination == self.path or destination.name in {"", ".", ".."}:
                raise AttemptDenied("recovery_destination_invalid")
            before = self._fresh_statement()
            with _private_directory(self._capsules) as fd:
                raw = _read(fd, self._name(before.generation, before.root))
            _validate(raw, self.authority_id, before.root)
            after = self._fresh_statement()
            if (before.generation, before.root) != (after.generation, after.root):
                raise AttemptDenied("recovery_witness_changed")
            with _private_directory(destination.parent) as fd:
                _publish(fd, destination.name, raw)
                _validate(_read(fd, destination.name), self.authority_id, before.root)
            return before.generation, before.root
        except AttemptDenied:
            raise
        except Exception as exc:
            raise AttemptDenied("recovery_candidate_unavailable") from exc
