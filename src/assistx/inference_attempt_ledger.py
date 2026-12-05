"""Single-authority durable inference reservations; not a production admission grant.

All routers must use one independently governed broker. SQLite transaction
durability alone cannot establish cross-host custody or rollback resistance.
This primitive neither starts a broker nor dispatches inference.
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
from typing import Any
from urllib.parse import quote

from .executor_security import ExecutorTokenCodec, ExecutorTokenError
from .owner_identity import TaskOwnerError, canonical_identity


class AttemptDenied(RuntimeError):
    pass


def _digest(*parts: object) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _id(value: Any) -> str:
    if type(value) is not str or not 1 <= len(value) <= 300 or any(c.isspace() for c in value):
        raise AttemptDenied("invalid_attempt_identity")
    return value


def _integer(value: Any, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise AttemptDenied("invalid_attempt_limit")
    return value


@dataclass(frozen=True)
class ClaimGrant:
    task_id: str
    claim_id: str
    agent_id: str
    owner_issuer: str
    owner_subject: str
    projection_generation: int
    expires_at_ms: int
    max_attempts: int

    @property
    def claim_key(self) -> str:
        return _digest("claim/v1", _id(self.task_id), _id(self.claim_id))

    @property
    def binding(self) -> str:
        owner = canonical_identity(vars(self))
        return _digest("binding/v1", self.claim_key, _id(self.agent_id),
                       owner["owner_issuer"], owner["owner_subject"],
                       _integer(self.projection_generation, 1, 2**63-1))


@dataclass(frozen=True)
class DispatchBinding:
    """Exact immutable physical runtime and provider request byte identity."""

    runtime_id: str
    provider_model: str
    artifact_sha256: str
    payload_sha256: str
    route: str
    slot_binding_sha256: str | None = None

    @property
    def digest(self) -> str:
        for value in (self.artifact_sha256, self.payload_sha256):
            if type(value) is not str or re.fullmatch(r"[0-9a-f]{64}", value) is None:
                raise AttemptDenied("invalid_dispatch_digest")
        if self.route not in {"chat_completions", "responses", "completions", "embeddings"}:
            raise AttemptDenied("invalid_dispatch_route")
        if self.slot_binding_sha256 is not None:
            if type(self.slot_binding_sha256) is not str or re.fullmatch(r"[0-9a-f]{64}", self.slot_binding_sha256) is None:
                raise AttemptDenied("invalid_slot_binding_digest")
            return _digest("dispatch/physical-slot/v1", _id(self.runtime_id),
                           _id(self.provider_model), self.artifact_sha256,
                           self.payload_sha256, self.route, self.slot_binding_sha256)
        return _digest("dispatch/v1", _id(self.runtime_id), _id(self.provider_model),
                       self.artifact_sha256, self.payload_sha256, self.route)


# Explicit schema extension; legacy reservations cannot be upgraded to bound ones.
DISPATCH_SCHEMA = """
CREATE TABLE dispatch_fences (
    request_key TEXT PRIMARY KEY REFERENCES reservations(request_key),
    binding_digest TEXT NOT NULL,
    consumed_at_ms INTEGER CHECK(consumed_at_ms IS NULL OR consumed_at_ms > 0)
);
"""


SCHEMA = """
CREATE TABLE authority (id INTEGER PRIMARY KEY CHECK(id=1), identity TEXT NOT NULL,
    highwater_ms INTEGER NOT NULL);
CREATE TABLE grants (claim_key TEXT PRIMARY KEY, binding TEXT NOT NULL,
    expires_ms INTEGER NOT NULL, maximum INTEGER NOT NULL, spent INTEGER NOT NULL DEFAULT 0,
    revoked INTEGER NOT NULL DEFAULT 0);
CREATE TABLE tokens (jti_key TEXT PRIMARY KEY, claim_key TEXT NOT NULL REFERENCES grants,
    token_digest TEXT NOT NULL, maximum INTEGER NOT NULL, spent INTEGER NOT NULL DEFAULT 0);
CREATE TABLE reservations (request_key TEXT PRIMARY KEY, claim_key TEXT NOT NULL REFERENCES grants,
    jti_key TEXT NOT NULL REFERENCES tokens, attempt INTEGER NOT NULL, request_digest TEXT NOT NULL,
    reserved_at_ms INTEGER NOT NULL);
""" + DISPATCH_SCHEMA


class DurableAttemptLedger:
    def __init__(self, path: Path, authority_id: str, verifier: ExecutorTokenCodec):
        if not path.is_absolute():
            raise AttemptDenied("absolute_ledger_path_required")
        self.path = path
        self.authority_id = _id(authority_id)
        self.verifier = verifier

    def _connect(self) -> sqlite3.Connection:
        try:
            parent, file = self.path.parent.lstat(), self.path.lstat()
            if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.geteuid()
                or parent.st_mode & 0o077 or not stat.S_ISREG(file.st_mode)
                or file.st_uid != os.geteuid() or file.st_mode & 0o077 or file.st_nlink != 1):
                raise AttemptDenied("ledger_custody_invalid")
            conn = sqlite3.connect("file:" + quote(str(self.path), safe="/") + "?mode=rw",
                                   uri=True, isolation_level=None, timeout=2)
            try:
                conn.execute("PRAGMA foreign_keys=ON")
                conn.execute("PRAGMA synchronous=FULL")
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT identity,highwater_ms FROM authority WHERE id=1").fetchone()
                now = int(time.time()*1000)
                if row is None or row[0] != self.authority_id or type(row[1]) is not int or row[1] > now:
                    raise AttemptDenied("authority_identity_or_clock_hold")
                return conn
            except BaseException:
                conn.close()
                raise
        except (OSError, sqlite3.Error) as exc:
            raise AttemptDenied("ledger_unavailable") from exc

    @contextmanager
    def _transaction(self):
        with closing(self._connect()) as conn, conn:
            self._advance_clock(conn)
            yield conn

    @staticmethod
    def _advance_clock(conn: sqlite3.Connection) -> None:
        now = int(time.time()*1000)
        row = conn.execute("SELECT highwater_ms FROM authority WHERE id=1").fetchone()
        if row is None or type(row[0]) is not int or row[0] > now:
            raise AttemptDenied("authority_clock_hold")
        conn.execute("UPDATE authority SET highwater_ms=? WHERE id=1", (now,))

    def provision(self, grant: ClaimGrant) -> None:
        """Operator-only explicit provisioning; never called by reserve()."""
        try:
            binding = grant.binding
            maximum = _integer(grant.max_attempts, 1, 100_000)
            expires = _integer(grant.expires_at_ms, 1, 2**63-1)
            with self._transaction() as conn:
                if expires <= int(time.time()*1000):
                    raise AttemptDenied("grant_expired")
                conn.execute("INSERT INTO grants(claim_key,binding,expires_ms,maximum) VALUES(?,?,?,?)",
                             (grant.claim_key, binding, expires, maximum))
        except (sqlite3.Error, TaskOwnerError) as exc:
            raise AttemptDenied("grant_provision_denied") from exc

    def revoke(self, grant: ClaimGrant) -> None:
        with self._transaction() as conn:
            changed = conn.execute("UPDATE grants SET revoked=1 WHERE claim_key=? AND binding=?",
                                   (grant.claim_key, grant.binding)).rowcount
            if changed != 1:
                raise AttemptDenied("grant_not_found")

    def _verified_request(self, token: str, request_id: str, model: str,
                          input_tokens: int, output_tokens: int):
        claims = self.verifier.decode(token, audience="auto-router")
        # Mobile requests require the stable owner/request identity, independent
        # phase permits and physical slot fence. The generic claim/JTI budget
        # cannot substitute for that contract, even with a valid executor token.
        if "mobile_artifact_scope" in claims:
            raise AttemptDenied("mobile_attempt_authority_required")
        owner = canonical_identity(claims)
        scopes = claims.get("scopes")
        aliases = claims.get("allowed_model_aliases")
        if (not isinstance(scopes, list) or not all(type(v) is str for v in scopes)
            or not isinstance(aliases, list) or not all(type(v) is str for v in aliases)
            or "inference" not in scopes or model not in aliases):
            raise AttemptDenied("model_or_scope_denied")
        _id(model)
        _integer(input_tokens, 1, _integer(claims.get("max_input_tokens"), 1, 10**9))
        _integer(output_tokens, 1, _integer(claims.get("max_output_tokens"), 1, 10**9))
        maximum = _integer(claims.get("max_attempts"), 1, 100_000)
        expiry = _integer(claims.get("exp"), 1, (2**63-1)//1000)*1000
        grant = ClaimGrant(_id(claims["task_id"]), _id(claims["claim_id"]), _id(claims["agent_id"]),
                           owner["owner_issuer"], owner["owner_subject"],
                           claims.get("projection_generation"), expiry, maximum)
        jti = _digest("jti/v1", _id(claims["jti"]))
        request = _digest("request/v1", _id(request_id))
        token_digest = _digest("token/v1", token)
        request_digest = _digest("request-content/v1", grant.binding, model, input_tokens, output_tokens)
        return grant, jti, request, token_digest, request_digest, expiry, maximum

    def reserve(self, token: str, *, request_id: str, model: str, input_tokens: int,
                output_tokens: int, dispatch: DispatchBinding | None = None) -> int:
        """Burn one attempt before dispatch; duplicate request IDs never re-authorize."""
        try:
            grant, jti, request, token_digest, request_digest, expiry, maximum = (
                self._verified_request(token, request_id, model, input_tokens, output_tokens)
            )
            binding_digest = dispatch.digest if dispatch is not None else None
            with self._transaction() as conn:
                now = int(time.time()*1000)
                row = conn.execute("SELECT binding,expires_ms,maximum,spent,revoked FROM grants WHERE claim_key=?",
                                   (grant.claim_key,)).fetchone()
                if (row is None or row[0] != grant.binding or row[4] != 0
                    or expiry <= now or row[1] < expiry or row[3] >= row[2]):
                    raise AttemptDenied("claim_grant_unavailable")
                if conn.execute("SELECT 1 FROM reservations WHERE request_key=?", (request,)).fetchone():
                    raise AttemptDenied("request_already_reserved")
                conn.execute("INSERT OR IGNORE INTO tokens(jti_key,claim_key,token_digest,maximum) VALUES(?,?,?,?)",
                             (jti, grant.claim_key, token_digest, maximum))
                t = conn.execute("SELECT claim_key,token_digest,maximum,spent FROM tokens WHERE jti_key=?",
                                 (jti,)).fetchone()
                if t is None or t[:3] != (grant.claim_key, token_digest, maximum) or t[3] >= maximum:
                    raise AttemptDenied("token_budget_or_identity_denied")
                attempt = row[3]+1
                conn.execute("UPDATE grants SET spent=spent+1 WHERE claim_key=?", (grant.claim_key,))
                conn.execute("UPDATE tokens SET spent=spent+1 WHERE jti_key=?", (jti,))
                conn.execute("INSERT INTO reservations VALUES(?,?,?,?,?,?)",
                             (request, grant.claim_key, jti, attempt, request_digest, now))
                if binding_digest is not None:
                    conn.execute("INSERT INTO dispatch_fences(request_key,binding_digest) VALUES(?,?)",
                                 (request, binding_digest))
                return attempt
        except (ExecutorTokenError, TaskOwnerError, sqlite3.Error, TypeError, ValueError, KeyError) as exc:
            raise AttemptDenied("attempt_reservation_denied") from exc


    def consume_dispatch(self, token: str, *, request_id: str, model: str,
                         input_tokens: int, output_tokens: int, dispatch: DispatchBinding) -> int:
        """Durably consume a bound reservation once. NOT production dispatch permission.

        Requires the same signed token, grant, request and physical runtime binding.
        The gateway must still establish live claim authority, exclusive provider
        custody and rollback protection before invoking any external effect.
        """
        try:
            grant, jti, request, token_digest, request_digest, expiry, maximum = (
                self._verified_request(token, request_id, model, input_tokens, output_tokens)
            )
            digest = dispatch.digest
            with self._transaction() as conn:
                now = int(time.time()*1000)
                row = conn.execute(
                    "SELECT r.claim_key,r.jti_key,r.attempt,r.request_digest,"
                    "g.binding,g.expires_ms,g.revoked,g.spent,g.maximum,"
                    "t.token_digest,t.maximum,t.spent,t.claim_key,"
                    "f.binding_digest,f.consumed_at_ms "
                    "FROM reservations r JOIN grants g ON r.claim_key=g.claim_key "
                    "JOIN tokens t ON r.jti_key=t.jti_key "
                    "JOIN dispatch_fences f ON r.request_key=f.request_key "
                    "WHERE r.request_key=?", (request,),
                ).fetchone()
                if (row is None or row[0] != grant.claim_key or row[1] != jti
                    or row[3] != request_digest or row[4] != grant.binding
                    or expiry <= now or row[5] < expiry or row[6] != 0
                    or not 1 <= row[2] <= row[7] <= row[8]
                    or row[9] != token_digest or row[10] != maximum
                    or not 1 <= row[11] <= maximum or row[12] != grant.claim_key
                    or row[13] != digest or row[14] is not None):
                    raise AttemptDenied("dispatch_fence_denied")
                changed = conn.execute(
                    "UPDATE dispatch_fences SET consumed_at_ms=? "
                    "WHERE request_key=? AND consumed_at_ms IS NULL", (now, request),
                ).rowcount
                if changed != 1:
                    raise AttemptDenied("dispatch_fence_denied")
                return row[2]
        except sqlite3.Error as exc:
            raise AttemptDenied("dispatch_fence_unavailable") from exc
        except (ExecutorTokenError, TaskOwnerError, TypeError, ValueError, KeyError) as exc:
            raise AttemptDenied("dispatch_fence_denied") from exc
