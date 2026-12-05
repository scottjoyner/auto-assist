"""Optional external monotonic witness for inference ledger mutations.

The external service must independently persist an atomic compare-and-advance
and protect its signing key and state against rollback. This module does not
implement that service or establish production dispatch permission.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from typing import Protocol

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .inference_attempt_ledger import AttemptDenied, DurableAttemptLedger

MAX_ROWS_PER_TABLE = 100_000
_TABLES = (
    ("authority", "id"), ("grants", "claim_key"), ("tokens", "jti_key"),
    ("reservations", "request_key"), ("dispatch_fences", "request_key"),
)


def state_root(conn: sqlite3.Connection) -> str:
    """Canonical bounded full-state commitment, under the caller's transaction."""
    digest = hashlib.sha256(b"assistx-attempt-state-v1\0")

    def add(value):
        raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"),
                         allow_nan=False).encode("utf-8")
        digest.update(len(raw).to_bytes(8, "big"))
        digest.update(raw)

    add("schema")
    for row in conn.execute("SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name"):
        add(row)
    # The mobile extension is explicit, never installed automatically. Legacy
    # roots remain byte-for-byte unchanged; partially installed schema fails.
    mobile_tables = (
        ("mobile_reservations", "request_sha256"),
        ("mobile_phase_permits", "permit_id"),
    )
    present = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_schema WHERE type='table' AND "
        "name IN ('mobile_reservations','mobile_phase_permits')"
    )}
    if present and present != {name for name, _ in mobile_tables}:
        raise AttemptDenied("mobile_witness_schema_incomplete")
    terminal_tables = (("core_terminals", "request_key"),) if conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='core_terminals'").fetchone() else ()
    for table, key in _TABLES + (mobile_tables if present else ()) + terminal_tables:
        add(table)
        for i, row in enumerate(conn.execute(f"SELECT * FROM {table} ORDER BY {key}")):
            if i >= MAX_ROWS_PER_TABLE:
                raise AttemptDenied("witness_state_limit")
            add(row)
    return digest.hexdigest()


@dataclass(frozen=True)
class WitnessStatement:
    authority_id: str
    generation: int
    root: str
    nonce: str
    signature: bytes

    def message(self) -> bytes:
        return json.dumps(["assistx-attempt-witness-v1", self.authority_id,
                           self.generation, self.root, self.nonce],
                          separators=(",", ":"), ensure_ascii=False).encode("utf-8")


class AttemptWitness(Protocol):
    def read(self, authority_id: str, nonce: str) -> WitnessStatement: ...

    def advance(self, authority_id: str, expected_generation: int, expected_root: str,
                next_root: str, nonce: str) -> WitnessStatement: ...


class WitnessedAttemptLedger(DurableAttemptLedger):
    """Witness-before-commit: any uncertain advancement leaves a hard hold.

    There is deliberately no automatic reseed or reconciliation. If the witness
    advances but the SQLite commit is lost, all further mutations are denied
    until an independent recovery procedure establishes exact continuity.
    """

    def __init__(self, path, authority_id, verifier, *, witness: AttemptWitness,
                 witness_key: Ed25519PublicKey):
        super().__init__(path, authority_id, verifier)
        if not isinstance(witness_key, Ed25519PublicKey):
            raise AttemptDenied("witness_key_required")
        self._witness = witness
        self._witness_key = witness_key

    def _verify(self, statement: WitnessStatement, nonce: str) -> None:
        if (not isinstance(statement, WitnessStatement)
            or statement.authority_id != self.authority_id or statement.nonce != nonce
            or type(statement.generation) is not int
            or not 0 <= statement.generation < 2**63-1
            or type(statement.root) is not str
            or re.fullmatch(r"[0-9a-f]{64}", statement.root) is None):
            raise AttemptDenied("witness_statement_invalid")
        try:
            self._witness_key.verify(statement.signature, statement.message())
        except Exception:
            raise AttemptDenied("witness_signature_invalid") from None

    def _stage_successor(self, conn: sqlite3.Connection, generation: int, root: str) -> None:
        """Optional durable successor staging before the independent CAS."""

    @contextmanager
    def _transaction(self):
        with closing(self._connect()) as conn, conn:
            nonce = secrets.token_hex(32)
            try:
                before = self._witness.read(self.authority_id, nonce)
                self._verify(before, nonce)
                if before.root != state_root(conn):
                    raise AttemptDenied("witness_state_mismatch")
            except AttemptDenied:
                raise
            except Exception:
                raise AttemptDenied("witness_read_unavailable") from None
            self._advance_clock(conn)
            yield conn
            # SQLite write lock is held throughout. The CAS is independent of
            # SQLite and must be durably committed before it returns success.
            next_root = state_root(conn)
            self._stage_successor(conn, before.generation + 1, next_root)
            nonce = secrets.token_hex(32)
            try:
                after = self._witness.advance(self.authority_id, before.generation,
                                              before.root, next_root, nonce)
                self._verify(after, nonce)
                if after.generation != before.generation + 1 or after.root != next_root:
                    raise AttemptDenied("witness_advance_mismatch")
            except AttemptDenied:
                raise
            except Exception:
                raise AttemptDenied("witness_advance_uncertain") from None
            # Context exit commits SQLite only after authenticated witness CAS.
