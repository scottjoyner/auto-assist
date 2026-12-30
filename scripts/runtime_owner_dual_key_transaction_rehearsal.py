"""Isolated SQLite caller rehearsal for the dual-key approval verifier.

NOT production integration. It demonstrates the required atomic caller boundary:
verify current roster + signed receipt, consume nonce/receipt hash, compare-and-swap
generation, and record the grant in one transaction. Test keys only.
"""
from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any

from runtime_owner_dual_key_receipt import SCOPE, verify_dual_receipt

_SHA256 = re.compile(r"[0-9a-f]{64}")
_MAX_GENERATION = 2**63 - 1


def initialize_rehearsal_store(
    path: Path, *, generation: int, roster_sha256: str, roster_active: bool = True
) -> None:
    """Create an isolated fixture database; never points at production storage."""
    if type(generation) is not int or not 0 <= generation <= _MAX_GENERATION:
        raise ValueError("dual_gate_initial_generation_invalid")
    if type(roster_sha256) is not str or not _SHA256.fullmatch(roster_sha256):
        raise ValueError("dual_gate_roster_hash_invalid")
    if type(roster_active) is not bool:
        raise ValueError("dual_gate_roster_active_invalid")
    connection = sqlite3.connect(path, timeout=10)
    try:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS approval_state (
                scope TEXT PRIMARY KEY,
                generation INTEGER NOT NULL CHECK (generation >= 0)
            );
            CREATE TABLE IF NOT EXISTS required_roster (
                scope TEXT PRIMARY KEY,
                roster_sha256 TEXT NOT NULL,
                active INTEGER NOT NULL CHECK (active IN (0, 1))
            );
            CREATE TABLE IF NOT EXISTS consumed_receipts (
                scope TEXT NOT NULL,
                nonce TEXT NOT NULL,
                receipt_sha256 TEXT NOT NULL,
                consumed_at_ms INTEGER NOT NULL,
                PRIMARY KEY (scope, nonce),
                UNIQUE (scope, receipt_sha256)
            );
            CREATE TABLE IF NOT EXISTS grants (
                scope TEXT NOT NULL,
                generation INTEGER NOT NULL,
                approval_id TEXT NOT NULL,
                manifest_checksum TEXT NOT NULL,
                roster_sha256 TEXT NOT NULL,
                receipt_sha256 TEXT NOT NULL,
                applied_at_ms INTEGER NOT NULL,
                PRIMARY KEY (scope, generation),
                UNIQUE (scope, approval_id)
            );
            """
        )
        connection.execute(
            "INSERT INTO approval_state(scope, generation) VALUES (?, ?)",
            (SCOPE, generation),
        )
        connection.execute(
            "INSERT INTO required_roster(scope, roster_sha256, active) VALUES (?, ?, ?)",
            (SCOPE, roster_sha256, int(roster_active)),
        )
        connection.commit()
    finally:
        connection.close()
def apply_dual_approval_transaction(
    path: Path,
    manifest: Any,
    receipt: dict[str, Any],
    owner_key: Any,
    security_key: Any,
    *,
    now_ms: int,
) -> dict[str, Any]:
    """Rehearse the atomic consumer transaction against a disposable SQLite DB.

    The verifier and every state check run after BEGIN IMMEDIATE. Any exception
    rolls back nonce consumption, generation advancement, and grant insertion.
    The caller must supply the independently current roster hash via this DB;
    this fixture stores only its active hash, not a real fleet roster.
    """
    connection = sqlite3.connect(path, timeout=10, isolation_level=None)
    try:
        connection.execute("PRAGMA busy_timeout = 10000")
        connection.execute("BEGIN IMMEDIATE")

        state = connection.execute(
            "SELECT generation FROM approval_state WHERE scope = ?", (SCOPE,)
        ).fetchone()
        roster = connection.execute(
            "SELECT roster_sha256, active FROM required_roster WHERE scope = ?",
            (SCOPE,),
        ).fetchone()
        if state is None or roster is None:
            raise ValueError("dual_gate_state_missing")
        current_generation = state[0]
        roster_sha256, roster_active = roster
        if roster_active != 1:
            raise ValueError("dual_gate_roster_inactive")
        if type(roster_sha256) is not str or not _SHA256.fullmatch(roster_sha256):
            raise ValueError("dual_gate_roster_hash_invalid")

        payload = getattr(manifest, "payload", None)
        if not isinstance(payload, dict):
            raise ValueError("dual_gate_manifest_invalid")
        expected = payload.get("expected_current_generation")
        if type(expected) is not int or expected != current_generation:
            raise ValueError("dual_gate_generation_cas_failed")

        receipt_sha256 = verify_dual_receipt(
            manifest,
            receipt,
            owner_key,
            security_key,
            required_roster_sha256=roster_sha256,
            now_ms=now_ms,
        )
        try:
            connection.execute(
                """
                INSERT INTO consumed_receipts(scope, nonce, receipt_sha256, consumed_at_ms)
                VALUES (?, ?, ?, ?)
                """,
                (SCOPE, receipt["nonce"], receipt_sha256, now_ms),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError("dual_gate_replay_rejected") from exc

        new_generation = payload["generation"]
        cursor = connection.execute(
            """
            UPDATE approval_state SET generation = ?
            WHERE scope = ? AND generation = ?
            """,
            (new_generation, SCOPE, current_generation),
        )
        if cursor.rowcount != 1:
            raise ValueError("dual_gate_generation_cas_failed")

        connection.execute(
            """
            INSERT INTO grants(
                scope, generation, approval_id, manifest_checksum,
                roster_sha256, receipt_sha256, applied_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                SCOPE,
                new_generation,
                receipt["approval_id"],
                receipt["manifest_checksum"],
                roster_sha256,
                receipt_sha256,
                now_ms,
            ),
        )
        connection.execute("COMMIT")
        return {
            "scope": SCOPE,
            "generation": new_generation,
            "approval_id": receipt["approval_id"],
            "receipt_sha256": receipt_sha256,
            "consumed_nonce": receipt["nonce"],
            "applied_at_ms": now_ms,
        }
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    finally:
        connection.close()
