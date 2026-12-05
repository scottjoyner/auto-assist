"""Durable, single-use custody of tool proposals; never an execution grant.

The producer and independent reviewer are trusted deployment roles. A separate
live authorization fence and rollback-resistant custody are still required
before any specialist effect. This module performs no tool calls.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey


class ToolCustodyHold(RuntimeError):
    pass


def _hash(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _json(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def _identity(value: str) -> bool:
    return type(value) is str and 1 <= len(value) <= 300 and all(33 <= ord(c) <= 126 for c in value)


def _hex(value: str) -> bool:
    return type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_argument_key")
        result[key] = value
    return result


@dataclass(frozen=True)
class ToolProposal:
    inference_request_id: str
    task_id: str
    claim_id: str
    owner_issuer: str
    owner_subject: str
    projection_generation: int
    binding_sha256: str
    response_sha256: str
    tool_call_id: str
    tool_name: str
    arguments_json: bytes
    schema_sha256: str

    def __post_init__(self):
        if (not all(_identity(v) for v in (self.inference_request_id, self.task_id,
                self.claim_id, self.owner_issuer, self.owner_subject, self.tool_call_id, self.tool_name))
                or type(self.projection_generation) is not int
                or not 1 <= self.projection_generation < 2**63
                or not all(_hex(v) for v in (self.binding_sha256, self.response_sha256, self.schema_sha256))
                or type(self.arguments_json) is not bytes or not 1 <= len(self.arguments_json) <= 8192):
            raise ToolCustodyHold("invalid_tool_proposal")
        try:
            args = json.loads(self.arguments_json, object_pairs_hook=_unique)
            if not isinstance(args, dict) or _json(args) != self.arguments_json:
                raise ValueError("noncanonical_arguments")
        except (ValueError, RecursionError, TypeError, UnicodeError):
            raise ToolCustodyHold("invalid_tool_arguments") from None

    @property
    def digest(self) -> str:
        return _hash(_json(["assistx-tool-proposal-v1", self.inference_request_id,
            self.task_id, self.claim_id, self.owner_issuer, self.owner_subject,
            self.projection_generation, self.binding_sha256, self.response_sha256,
            self.tool_call_id, self.tool_name, _hash(self.arguments_json), self.schema_sha256]))


@dataclass(frozen=True)
class Review:
    authority_id: str
    proposal_sha256: str
    review_id: str
    expires_at_ms: int
    signature: bytes

    def message(self) -> bytes:
        return _json(["assistx-tool-review-v1", self.authority_id, self.proposal_sha256,
                      self.review_id, self.expires_at_ms])


SCHEMA = """
CREATE TABLE custody (id INTEGER PRIMARY KEY CHECK(id=1), authority_id TEXT NOT NULL,
    highwater_ms INTEGER NOT NULL);
CREATE TABLE proposals (request_key TEXT PRIMARY KEY, proposal_digest TEXT UNIQUE NOT NULL,
    recorded_at_ms INTEGER NOT NULL, review_key TEXT UNIQUE, reserved_at_ms INTEGER,
    CHECK((review_key IS NULL)=(reserved_at_ms IS NULL)));
"""


class ToolProposalCustody:
    def __init__(self, path: Path, authority_id: str, review_key: Ed25519PublicKey):
        if not path.is_absolute() or not _identity(authority_id) or not isinstance(review_key, Ed25519PublicKey):
            raise ToolCustodyHold("invalid_tool_custody_configuration")
        self.path, self.authority_id, self.review_key = path, authority_id, review_key

    @contextmanager
    def _fence(self, conn: sqlite3.Connection):
        """Optional independent transaction witness; no default authority."""
        yield

    @contextmanager
    def _transaction(self):
        try:
            parent, db = self.path.parent.lstat(), self.path.lstat()
            if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.geteuid() or parent.st_mode & 0o077
                    or not stat.S_ISREG(db.st_mode) or db.st_uid != os.geteuid()
                    or db.st_mode & 0o077 or db.st_nlink != 1):
                raise ToolCustodyHold("tool_custody_path_invalid")
            with closing(sqlite3.connect("file:" + quote(str(self.path), safe="/") + "?mode=rw",
                                         uri=True, timeout=2)) as conn, conn:
                conn.execute("PRAGMA foreign_keys=ON")
                conn.execute("PRAGMA synchronous=FULL")
                conn.execute("BEGIN IMMEDIATE")
                with self._fence(conn):
                    now = int(time.time()*1000)
                    row = conn.execute("SELECT authority_id,highwater_ms FROM custody WHERE id=1").fetchone()
                    if row is None or row[0] != self.authority_id or type(row[1]) is not int or row[1] > now:
                        raise ToolCustodyHold("tool_custody_identity_or_clock_hold")
                    conn.execute("UPDATE custody SET highwater_ms=? WHERE id=1", (now,))
                    yield conn, now
        except (OSError, sqlite3.Error):
            raise ToolCustodyHold("tool_custody_unavailable") from None

    def record(self, proposal: ToolProposal) -> str:
        """Trusted gateway records one proposal per globally unique inference request."""
        with self._transaction() as (conn, now):
            conn.execute("INSERT INTO proposals(request_key,proposal_digest,recorded_at_ms) VALUES(?,?,?)",
                         (_hash(proposal.inference_request_id.encode()), proposal.digest, now))
        return proposal.digest

    def reserve(self, proposal: ToolProposal, review: Review) -> str:
        """Consume one independent review, not permission to execute a specialist."""
        if (review.authority_id != self.authority_id or review.proposal_sha256 != proposal.digest
                or not _identity(review.review_id) or type(review.expires_at_ms) is not int
                or not 1 <= review.expires_at_ms < 2**63):
            raise ToolCustodyHold("review_binding_mismatch")
        try:
            self.review_key.verify(review.signature, review.message())
        except Exception:
            raise ToolCustodyHold("review_signature_invalid") from None
        with self._transaction() as (conn, now):
            if review.expires_at_ms <= now:
                raise ToolCustodyHold("review_expired")
            changed = conn.execute("UPDATE proposals SET review_key=?,reserved_at_ms=? "
                "WHERE request_key=? AND proposal_digest=? AND reserved_at_ms IS NULL",
                (_hash(review.review_id.encode()), now, _hash(proposal.inference_request_id.encode()),
                 proposal.digest)).rowcount
            if changed != 1:
                raise ToolCustodyHold("proposal_missing_or_reserved")
        return proposal.digest
