"""Unix-only gateway signer candidate. No listener or production key provisioned.

Serve must connect over a private Unix socket from an independently verified
process identity. This component cannot authenticate a Tailnet user itself;
its deployment depends on Serve stripping spoofed identity headers. The caller
must independently establish that provenance before enabling the signer.
"""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import socket
import stat
import struct
import time
from dataclasses import dataclass
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

_DOMAIN = b"assistx-kipnerter-owner-assertion-v1\0"
_PATH = re.compile(r"/api/v1/model/requests(?:/kmr:[0-9a-f]{32})?\Z")
_LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+@-]{0,255}\Z")
_MAX_BODY = 2 * 1024 * 1024


class GatewayDenied(ValueError):
    pass


def load_private_key(path: Path) -> Ed25519PrivateKey:
    if not path.is_absolute():
        raise GatewayDenied("private signing key path must be absolute")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as f:
        meta = os.fstat(f.fileno())
        if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid()
                or stat.S_IMODE(meta.st_mode) != 0o600 or not 1 <= meta.st_size <= 4096):
            raise GatewayDenied("private signing key custody invalid")
        data = f.read(4097)
    if len(data) > 4096:
        raise GatewayDenied("private signing key oversized")
    key = serialization.load_pem_private_key(data, password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise GatewayDenied("private signing key type invalid")
    return key


@dataclass(frozen=True)
class UnixIngressPeer:
    pid: int
    uid: int
    gid: int

    def verify(self, connection: socket.socket) -> None:
        if connection.family != socket.AF_UNIX or connection.type & socket.SOCK_STREAM != socket.SOCK_STREAM:
            raise GatewayDenied("Unix stream required")
        if self.pid <= 0 or self.uid < 0 or self.gid < 0:
            raise GatewayDenied("invalid pinned ingress peer")
        observed = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
        if observed != (self.pid, self.uid, self.gid):
            raise GatewayDenied("unapproved Unix ingress process")


def _encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


class MobileUnixGatewaySigner:
    def __init__(self, *, key: Ed25519PrivateKey, ingress: UnixIngressPeer,
                 allowed_logins: frozenset[str], issuer: str, audience: str):
        if (not isinstance(key, Ed25519PrivateKey) or not allowed_logins
                or any(not _LOGIN.fullmatch(v) for v in allowed_logins)
                or not issuer or not audience or len(issuer) > 256 or len(audience) > 256):
            raise GatewayDenied("invalid gateway configuration")
        self._key = key
        self._ingress = ingress
        self._logins = allowed_logins
        self._issuer = issuer
        self._audience = audience

    def forward_headers(self, connection: socket.socket, *, method: str, path: str,
                        headers: list[tuple[str, str]], body: bytes) -> dict[str, str]:
        self._ingress.verify(connection)
        if (not _PATH.fullmatch(path) or (method, path == "/api/v1/model/requests") not in
                {("POST", True), ("GET", False)} or type(body) is not bytes or len(body) > _MAX_BODY
                or (method == "GET" and body)):
            raise GatewayDenied("invalid mobile gateway request")
        logins = [v for k, v in headers if k.lower() == "tailscale-user-login"]
        if (len(logins) != 1 or not _LOGIN.fullmatch(logins[0]) or logins[0] not in self._logins
                or any(k.lower() in {"authorization", "x-kipnerter-owner-assertion", "x-assistx-executor-identity"}
                       for k, _ in headers)):
            raise GatewayDenied("unapproved ingress identity")
        login = logins[0]
        now = int(time.time())
        claims = {"aud": self._audience, "owner_issuer": self._issuer, "owner_subject": login,
                  "method": method, "path": path, "body_sha256": hashlib.sha256(body).hexdigest(),
                  "iat": now, "exp": now+20}
        raw = json.dumps(claims, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()
        assertion = _encode(raw) + "." + _encode(self._key.sign(_DOMAIN+raw))
        # Only these newly constructed headers cross the trust boundary.
        return {"Tailscale-User-Login": login, "X-Kipnerter-Owner-Assertion": assertion,
                "Content-Type": "application/json", "Accept": "application/json", "Cache-Control": "no-store"}

    def forward(self, connection: socket.socket, *, method: str, path: str,
                headers: list[tuple[str, str]], body: bytes) -> tuple[int, bytes]:
        """Fixed loopback backend, no redirects, no retries, bounded response."""
        outgoing = self.forward_headers(connection, method=method, path=path, headers=headers, body=body)
        backend = http.client.HTTPConnection("127.0.0.1", 8000, timeout=5)
        try:
            backend.request(method, path, body=body, headers=outgoing)
            response = backend.getresponse()
            data = response.read(65537)
            if len(data) > 65536 or response.status not in (200, 202, 401, 403, 404, 409, 422, 503):
                raise GatewayDenied("backend response unavailable")
            if response.status in (200, 202):
                decoded = json.loads(data)
                request_id = (json.loads(body).get("request_id") if method == "POST" else path.rsplit("/", 1)[-1])
                if (type(decoded) is not dict or decoded.get("request_id") != request_id
                        or type(decoded.get("schema_version")) is not int or decoded["schema_version"] != 1
                        or decoded.get("state") not in {"staged", "queued", "running", "failed", "cancelled", "hold", "completion_unverified"}
                        or decoded.get("completion_verified") is not False or decoded.get("execution_authorized") is not False):
                    raise GatewayDenied("backend response invalid")
                safe = {k: decoded[k] for k in ("schema_version", "request_id", "state", "completion_verified", "execution_authorized")}
            else:
                # Validation errors can echo submitted prompt text. Never relay
                # arbitrary diagnostics from the backend across this boundary.
                safe = {"detail": {"error": "mobile_gateway_request_unavailable"}}
            return response.status, json.dumps(safe, separators=(",", ":")).encode()
        finally:
            backend.close()
