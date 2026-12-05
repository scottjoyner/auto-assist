"""Private Unix HTTP listener for the staged-request signer. Never auto-started.

Only a supervised, independently qualified Serve ingress may be pinned.
The listener takes an already-constructed signer and an absolute private
socket path. No TCP listen, production credentials, or Serve mutation here.
"""
from __future__ import annotations

import os
import re
import select
import socket
import stat
import time
from pathlib import Path

from .mobile_unix_gateway_signer import GatewayDenied, MobileUnixGatewaySigner

_HEADER = re.compile(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+\Z")
_TARGET = re.compile(rb"/api/v1/model/requests(?:/kmr:[0-9a-f]{32})?\Z")
_MAX_HEADER = 16384
_MAX_BODY = 2 * 1024 * 1024


def _receive(connection, deadline, count):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise GatewayDenied("ingress deadline")
    connection.settimeout(remaining)
    chunk = connection.recv(count)
    if not chunk:
        raise GatewayDenied("incomplete ingress request")
    return chunk


def read_request(connection, *, deadline):
    buf = bytearray()
    while b"\r\n\r\n" not in buf:
        buf.extend(_receive(connection, deadline, min(4096, _MAX_HEADER + 1 - len(buf))))
        if len(buf) > _MAX_HEADER and b"\r\n\r\n" not in buf:
            raise GatewayDenied("oversized headers")
    raw, body = bytes(buf).split(b"\r\n\r\n", 1)
    if len(raw) > _MAX_HEADER:
        raise GatewayDenied("oversized headers")
    lines = raw.split(b"\r\n")
    if len(lines) > 65:
        raise GatewayDenied("too many headers")
    method, target, version = lines[0].split(b" ")
    if method not in (b"POST", b"GET") or version != b"HTTP/1.1" or not _TARGET.fullmatch(target):
        raise GatewayDenied("unsupported request target")
    if (method == b"POST") != (target == b"/api/v1/model/requests"):
        raise GatewayDenied("unsupported request method")
    headers = []
    seen = set()
    for line in lines[1:]:
        name, sep, value = line.partition(b":")
        name = name.lower()
        if (not sep or not _HEADER.fullmatch(name) or name in seen
                or any(c < 32 or c > 126 for c in value)):
            raise GatewayDenied("ambiguous HTTP headers")
        seen.add(name)
        headers.append((name.decode("ascii"), value.decode("ascii").strip()))
    values = dict(headers)
    if not values.get("host") or seen.intersection({b"transfer-encoding", b"expect", b"upgrade", b"trailer"}):
        raise GatewayDenied("unsupported HTTP framing")
    size = values.get("content-length", "0")
    if not re.fullmatch(r"0|[1-9][0-9]{0,6}", size):
        raise GatewayDenied("invalid content length")
    length = int(size)
    if (length > _MAX_BODY or len(body) > length or (method == b"GET" and length)
            or (method == b"POST" and (not length or values.get("content-type") != "application/json"))):
        raise GatewayDenied("invalid request body")
    payload = bytearray(body)
    while len(payload) < length:
        payload.extend(_receive(connection, deadline, min(65536, length-len(payload))))
    return method.decode(), target.decode(), headers, bytes(payload)


class PrivateUnixGatewayListener:
    def __init__(self, *, path: Path, signer: MobileUnixGatewaySigner):
        if not path.is_absolute():
            raise GatewayDenied("absolute Unix socket path required")
        parent = path.parent
        meta = parent.lstat()
        if (not stat.S_ISDIR(meta.st_mode) or meta.st_uid != os.getuid()
                or stat.S_IMODE(meta.st_mode) != 0o700 or parent.resolve() != parent):
            raise GatewayDenied("private socket directory required")
        self.path = path
        self.signer = signer
        self._pidfd = os.pidfd_open(signer._ingress.pid)
        self._socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._identity = None
        try:
            self._socket.bind(str(path))  # Never unlink or replace an existing path.
            created = path.lstat()
            self._identity = (created.st_dev, created.st_ino)
            path.chmod(0o600)
            self._socket.listen(8)
        except BaseException:
            self.close()
            raise

    def _verify_live_peer(self, connection):
        if select.select([self._pidfd], [], [], 0)[0]:
            raise GatewayDenied("pinned ingress process exited")
        self.signer._ingress.verify(connection)

    def serve_once(self, *, accept_timeout=5):
        self._socket.settimeout(accept_timeout)
        connection, _ = self._socket.accept()
        with connection:
            try:
                self._verify_live_peer(connection)
                method, path, headers, body = read_request(connection, deadline=time.monotonic()+5)
                self._verify_live_peer(connection)
                code, data = self.signer.forward(connection, method=method, path=path, headers=headers, body=body)
            except Exception:
                code, data = 403, b'{"detail":{"error":"mobile_gateway_request_unavailable"}}'
            # One bounded response per connection, never a keepalive or proxy tunnel.
            connection.settimeout(2)
            try:
                connection.sendall(f"HTTP/1.1 {code} Response\r\nContent-Type: application/json\r\nCache-Control: no-store\r\nConnection: close\r\nContent-Length: {len(data)}\r\n\r\n".encode()+data)
            except OSError:
                pass

    def close(self):
        self._socket.close()
        if self._pidfd is not None:
            os.close(self._pidfd)
            self._pidfd = None
        try:
            meta = self.path.lstat()
            if self._identity == (meta.st_dev, meta.st_ino) and stat.S_ISSOCK(meta.st_mode):
                self.path.unlink()
        except FileNotFoundError:
            pass
