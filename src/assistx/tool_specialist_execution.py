"""Opt-in witnessed specialist execution and terminal digest custody.

Requires independently governed witness and authority lease. Only deployment-
registered handlers are callable. A lease must verify live claim, original
consumption evidence, reviewed arguments and actual handler custody. This is
not a sandbox for arbitrary code or a default production executor.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
import time
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from typing import Any, Protocol

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from .tool_proposal_custody import (
    SCHEMA, Review, ToolCustodyHold, ToolProposal, ToolProposalCustody, _hash, _hex, _json,
)

RESULT_LIMIT = 65536
MAX_ROWS = 100_000
WITNESSED_SCHEMA = SCHEMA + """
CREATE TABLE specialist_results (proposal_digest TEXT PRIMARY KEY REFERENCES proposals(proposal_digest),
    review_key TEXT UNIQUE NOT NULL, result_digest TEXT NOT NULL,
    result_bytes INTEGER NOT NULL CHECK(result_bytes BETWEEN 1 AND 65536),
    completed_at_ms INTEGER NOT NULL);
"""


def custody_root(conn: sqlite3.Connection) -> str:
    """Commit to the schema and every row of the dedicated custody database."""
    tables = (("custody", "id"), ("proposals", "request_key"),
              ("specialist_results", "proposal_digest"))
    actual = {r[0] for r in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    if actual != {name for name, _ in tables}:
        raise ToolCustodyHold("specialist_custody_schema_invalid")
    digest = hashlib.sha256(b"assistx-tool-custody-state-v1\0")

    def add(value):
        raw = _json(value)
        digest.update(len(raw).to_bytes(8, "big"))
        digest.update(raw)

    for row in conn.execute("SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name"):
        add(row)
    for table, key in tables:
        add(table)
        for i, row in enumerate(conn.execute(f"SELECT * FROM {table} ORDER BY {key}")):
            if i >= MAX_ROWS:
                raise ToolCustodyHold("specialist_custody_state_limit")
            add(row)
    return digest.hexdigest()


class SignedStatement(Protocol):
    authority_id: str
    generation: int
    root: str
    nonce: str
    signature: bytes


class CustodyWitness(Protocol):
    """Compatible with AttemptWitness wire messages, with a distinct authority."""
    def read(self, authority_id: str, nonce: str) -> SignedStatement: ...
    def advance(self, authority_id: str, expected_generation: int, expected_root: str,
                next_root: str, nonce: str) -> SignedStatement: ...


class WitnessedToolCustody(ToolProposalCustody):
    """Witness-before-commit. Uncertain advancement is a hard hold, never reseeded."""

    def __init__(self, path, authority_id, review_key, *, witness: CustodyWitness,
                 witness_key: Ed25519PublicKey):
        super().__init__(path, authority_id, review_key)
        if (not isinstance(witness_key, Ed25519PublicKey)
                or witness_key.public_bytes(Encoding.Raw, PublicFormat.Raw)
                == review_key.public_bytes(Encoding.Raw, PublicFormat.Raw)):
            raise ToolCustodyHold("independent_tool_witness_key_required")
        self._witness, self._witness_key = witness, witness_key

    def _verify(self, statement: SignedStatement, nonce: str) -> None:
        if (statement.authority_id != self.authority_id or statement.nonce != nonce
                or type(statement.generation) is not int or not 0 <= statement.generation < 2**63-1
                or type(statement.root) is not str or not re.fullmatch(r"[0-9a-f]{64}", statement.root)):
            raise ToolCustodyHold("tool_witness_statement_invalid")
        # Match the existing inference witness wire format; never trust a
        # statement object's own message() implementation.
        raw = json.dumps(["assistx-attempt-witness-v1", self.authority_id, statement.generation,
                          statement.root, nonce], separators=(",", ":"), ensure_ascii=False).encode()
        self._witness_key.verify(statement.signature, raw)

    @contextmanager
    def _fence(self, conn: sqlite3.Connection):
        try:
            nonce = secrets.token_hex(32)
            before = self._witness.read(self.authority_id, nonce)
            self._verify(before, nonce)
            if before.root != custody_root(conn):
                raise ToolCustodyHold("tool_witness_root_mismatch")
        except ToolCustodyHold:
            raise
        except Exception:
            raise ToolCustodyHold("tool_witness_read_unverified") from None
        yield
        try:
            root = custody_root(conn)
            nonce = secrets.token_hex(32)
            after = self._witness.advance(self.authority_id, before.generation, before.root, root, nonce)
            self._verify(after, nonce)
            if after.generation != before.generation + 1 or after.root != root:
                raise ToolCustodyHold("tool_witness_advance_mismatch")
        except ToolCustodyHold:
            raise
        except Exception:
            raise ToolCustodyHold("tool_witness_advance_uncertain") from None

    def complete(self, proposal: ToolProposal, review: Review, raw: bytes) -> str:
        """Trusted executor stores a terminal digest, not raw result or execution permission."""
        if type(raw) is not bytes or not 0 < len(raw) <= RESULT_LIMIT:
            raise ToolCustodyHold("specialist_result_size_invalid")
        result = _hash(raw)
        review_key = _hash(review.review_id.encode())
        with self._transaction() as (conn, now):
            row = conn.execute("SELECT review_key,reserved_at_ms FROM proposals WHERE proposal_digest=?",
                               (proposal.digest,)).fetchone()
            if (review.authority_id != self.authority_id or review.proposal_sha256 != proposal.digest
                    or row is None or row[0] != review_key or not 0 < row[1] <= now < review.expires_at_ms):
                raise ToolCustodyHold("specialist_completion_not_reserved")
            self.review_key.verify(review.signature, review.message())
            conn.execute("INSERT INTO specialist_results VALUES(?,?,?,?,?)",
                         (proposal.digest, review_key, result, len(raw), now))
        return result


@dataclass(frozen=True)
class Specialist:
    schema_sha256: str
    validate: Callable[[dict], None] = field(repr=False)
    handler: Callable[[dict], dict] = field(repr=False)


class SpecialistLease(Protocol):
    def assert_current(self, proposal: ToolProposal, review: Review, specialist: Specialist) -> None: ...


@dataclass(frozen=True)
class SpecialistResult:
    proposal_sha256: str
    result_sha256: str
    result_bytes: bytes = field(repr=False)


Authority = Callable[[ToolProposal, Review, Specialist], AbstractContextManager[SpecialistLease]]


class SpecialistExecutor:
    """Reserve once, run one registered handler, commit digest, then publish result.

    Handler effects are not transactional with the ledger. On any uncertainty,
    withhold the result and never retry automatically. Deployment must enforce
    handler runtime/resource bounds and independently fence actual effects.
    """

    def __init__(self, custody: WitnessedToolCustody, *, specialists: Mapping[str, Specialist],
                 authority: Authority):
        if (not isinstance(custody, WitnessedToolCustody) or not callable(authority)
                or not specialists or any(not isinstance(s, Specialist) or not _hex(s.schema_sha256)
                    or not callable(s.validate) or not callable(s.handler) for s in specialists.values())):
            raise ToolCustodyHold("specialist_executor_configuration_invalid")
        self._custody, self._registry, self._authority = custody, dict(specialists), authority

    def execute(self, proposal: ToolProposal, review: Review) -> SpecialistResult:
        try:
            specialist = self._registry[proposal.tool_name]
            if specialist.schema_sha256 != proposal.schema_sha256:
                raise ToolCustodyHold("specialist_schema_mismatch")
            args = json.loads(proposal.arguments_json)
            specialist.validate(args)
            if _json(args) != proposal.arguments_json:
                raise ToolCustodyHold("specialist_validator_mutated_arguments")
            with self._authority(proposal, review, specialist) as lease:
                def check():
                    if int(time.time()*1000) >= review.expires_at_ms:
                        raise ToolCustodyHold("specialist_review_expired")
                    lease.assert_current(proposal, review, specialist)

                check()
                self._custody.reserve(proposal, review)
                check()
                result = specialist.handler(args)
                if not isinstance(result, dict):
                    raise ToolCustodyHold("specialist_result_invalid")
                raw = _json(result)
                if not 0 < len(raw) <= RESULT_LIMIT:
                    raise ToolCustodyHold("specialist_result_size_invalid")
                check()
                digest = self._custody.complete(proposal, review, raw)
                check()
                return SpecialistResult(proposal.digest, digest, raw)
        except Exception:
            raise ToolCustodyHold("specialist_execution_unverified") from None
