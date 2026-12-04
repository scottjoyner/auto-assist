"""Opt-in verification boundary for staged mobile requests only.

A Tailnet login header and proxy address alone do not establish task ownership.
An independently authenticated gateway must sign the exact request using a
separate key. This module contains no signer, provisioning, or dispatch grant.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import stat
import time
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi import Request
from fastapi.responses import JSONResponse

from .owner_identity import canonical_identity, owner_required
from .mobile_agent_routes import _require_evidence_peer, _tailnet_identity

_PATH = re.compile(r"/api/v1/model/requests(?:/kmr:[0-9a-f]{32})?\Z")
_HEADER = b"x-kipnerter-owner-assertion"
_DOMAIN = b"assistx-kipnerter-owner-assertion-v1\0"
_MAX_BODY = 2 * 1024 * 1024
_FIELDS = {"aud", "owner_issuer", "owner_subject", "method", "path", "body_sha256", "iat", "exp"}


def _decode(value: str) -> bytes:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ValueError("invalid encoding")
    data = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    if base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii") != value:
        raise ValueError("noncanonical encoding")
    return data


def _key() -> Ed25519PublicKey:
    path = os.environ.get("KIPNERTER_OWNER_ASSERTION_PUBLIC_KEY_FILE", "")
    pin = os.environ.get("KIPNERTER_OWNER_ASSERTION_PUBLIC_KEY_SHA256", "")
    if not os.path.isabs(path) or not re.fullmatch(r"[0-9a-f]{64}", pin):
        raise ValueError("owner verifier not configured")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as f:
        meta = os.fstat(f.fileno())
        if not stat.S_ISREG(meta.st_mode) or meta.st_mode & 0o022 or not 1 <= meta.st_size <= 4096:
            raise ValueError("invalid owner key custody")
        raw = f.read(4097)
    if len(raw) > 4096:
        raise ValueError("oversized owner key")
    key = serialization.load_pem_public_key(raw)
    if not isinstance(key, Ed25519PublicKey):
        raise ValueError("invalid owner key type")
    digest = hashlib.sha256(key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)).hexdigest()
    if not hmac.compare_digest(digest, pin):
        raise ValueError("owner key pin mismatch")
    return key


def _verify(assertion: str, *, key: Ed25519PublicKey, login: str, method: str,
            path: str, body: bytes, now: int) -> dict[str, Any]:
    if len(assertion) > 8192:
        raise ValueError("oversized assertion")
    payload, signature = assertion.split(".")
    raw = _decode(payload)
    key.verify(_decode(signature), _DOMAIN + raw)
    claims = json.loads(raw)
    if type(claims) is not dict or set(claims) != _FIELDS:
        raise ValueError("invalid assertion fields")
    canonical = json.dumps(claims, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()
    if raw != canonical:
        raise ValueError("noncanonical assertion")
    issuer = os.environ.get("KIPNERTER_OWNER_ASSERTION_ISSUER", "")
    audience = os.environ.get("KIPNERTER_OWNER_ASSERTION_AUDIENCE", "")
    identity = canonical_identity(claims, origin="gateway assertion")
    if not issuer or not audience or identity["owner_issuer"] != issuer or claims["aud"] != audience:
        raise ValueError("wrong assertion authority")
    if identity["owner_subject"] != login or claims["method"] != method or claims["path"] != path:
        raise ValueError("wrong assertion binding")
    if (type(claims["iat"]) is not int or type(claims["exp"]) is not int
            or not claims["iat"] <= now < claims["exp"] <= claims["iat"] + 30):
        raise ValueError("assertion expired or invalid lifetime")
    if claims["body_sha256"] != hashlib.sha256(body).hexdigest():
        raise ValueError("request body mismatch")
    return {**identity, "authenticated": True}


class MobileGatewayOwnerMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if scope.get("type") != "http" or not (path == "/api/v1/model/requests" or path.startswith("/api/v1/model/requests/")):
            await self.app(scope, receive, send)
            return
        # Never consume or trust a caller/upstream state label on this boundary.
        state = dict(scope.get("state") or {})
        state.pop("verified_owner", None)
        scope = {**scope, "state": state}
        headers = list(scope.get("headers") or [])
        assertions = [v for k, v in headers if k.lower() == _HEADER]
        scope["headers"] = [(k,v) for k,v in headers if k.lower() != _HEADER]
        if not owner_required() or os.getenv("KIPNERTER_MOBILE_STAGING_ENABLED", "").lower() != "true":
            await JSONResponse(status_code=503, content={"detail":{"error":"mobile_staging_unavailable"}})(scope, receive, send)
            return
        try:
            if not _PATH.fullmatch(path):
                raise ValueError("invalid assertion target")
            request = Request(scope)
            _require_evidence_peer(request)
            identity = _tailnet_identity(request)
            if identity is None or len(assertions) != 1:
                raise ValueError("missing gateway identity")
            # Do not authorize ambiguous duplicate identity headers or alternate
            # encoded paths, query strings, or methods outside this contract.
            if sum(k.lower() == b"tailscale-user-login" for k, _ in headers) != 1:
                raise ValueError("ambiguous login")
            method = scope.get("method")
            if (scope.get("raw_path", path.encode()) != path.encode() or scope.get("query_string")
                    or (method,path == "/api/v1/model/requests") not in {("POST",True),("GET",False)}):
                raise ValueError("invalid assertion target")
            key = _key()
            body = bytearray()
            async with asyncio.timeout(5):
                while True:
                    event = await receive()
                    if event.get("type") != "http.request":
                        raise ValueError("incomplete request")
                    chunk = event.get("body", b"")
                    if len(body) + len(chunk) > _MAX_BODY:
                        raise ValueError("oversized request")
                    body.extend(chunk)
                    if not event.get("more_body", False):
                        break
            if method == "GET" and body:
                raise ValueError("unexpected read body")
            state["verified_owner"] = _verify(assertions[0].decode("ascii"), key=key,
                login=identity[0], method=method, path=path, body=bytes(body), now=int(time.time()))
        except Exception:
            # No private diagnostics, assertion, login, or request bytes returned.
            await JSONResponse(status_code=403, content={"detail":{"error":"verified_owner_required"}})(scope, receive, send)
            return
        sent = False
        async def replay():
            nonlocal sent
            if not sent:
                sent = True
                return {"type":"http.request", "body":bytes(body), "more_body":False}
            return await receive()
        await self.app(scope, replay, send)
