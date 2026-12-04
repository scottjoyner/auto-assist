#!/usr/bin/env python3
"""mTLS front end for the independently hosted graph checkpoint witness."""
import argparse
import hashlib
import ipaddress
import json
import os
import sqlite3
import ssl
import stat
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from assistx.heavy_agent_graph_tpm import (
    TPM2NVExtendGuard,
    TPMEventJournal,
    TPMEventJournalWitnessAuthority,
    TPMGuardError,
)
from assistx.heavy_agent_graph_witness import (
    SQLiteWitnessAuthority,
    TPM2ToolsNvCounter,
    TPMAnchoredSQLiteWitnessAuthority,
    WitnessCounterError,
)


class Handler(BaseHTTPRequestHandler):
    server_version = "GraphCheckpointWitness/1"
    sys_version = ""

    def setup(self):
        super().setup()
        self.connection.settimeout(5)

    def log_message(self, fmt, *args):
        # Never log request bodies, challenges, identities, or certificate data.
        return

    def _reply(self, status, body):
        raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        peer = self.connection.getpeercert(binary_form=True)
        if not peer or hashlib.sha256(peer).hexdigest() not in self.server.allowed_clients:
            self._reply(403, {"error": "client certificate not authorized"})
            return
        if self.path not in ("/v1/read", "/v1/advance"):
            self._reply(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "-1"))
            if not 0 < length <= 16 * 1024:
                raise ValueError("request size rejected")
            if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
                raise ValueError("content type rejected")
            payload = json.loads(self.rfile.read(length))
            expected_keys = ({"scope", "identity_sha256", "challenge"} if self.path == "/v1/read"
                else {"scope", "identity_sha256", "expected", "proposed", "challenge"})
            if not isinstance(payload, dict) or set(payload) != expected_keys:
                raise ValueError("request envelope rejected")
            if self.path == "/v1/read":
                body, signature = self.server.authority.read(
                    payload["scope"], payload["identity_sha256"], payload["challenge"])
            else:
                body, signature = self.server.authority.compare_and_advance(
                    payload["scope"], payload["identity_sha256"], payload["expected"],
                    payload["proposed"], payload["challenge"])
            import base64
            self._reply(200, {"body": body,
                "signature": base64.b64encode(signature).decode("ascii")})
        except (
            KeyError, TypeError, ValueError, OSError, sqlite3.Error,
            TPMGuardError, WitnessCounterError,
        ):
            self._reply(409, {"error": "witness operation rejected"})


def validate_bind_address(host: str):
    """Accept loopback, RFC1918, ULA, and Tailscale CGNAT interface addresses.

    Tailscale IPv4 addresses use RFC 6598 shared address space (100.64.0.0/10),
    which Python's ipaddress module does not classify as private. The listener
    still binds one literal address; wildcard and public binds remain denied.
    """
    try:
        bind_address = ipaddress.ip_address(host)
    except ValueError as exc:
        raise ValueError(
            "host must be a literal private, loopback, or Tailscale IP address"
        ) from exc
    allowed_networks = tuple(ipaddress.ip_network(network) for network in (
        "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
        "fc00::/7", "100.64.0.0/10",
    ))
    if (bind_address.is_unspecified or not bind_address.is_loopback
            and not any(bind_address in network for network in allowed_networks)):
        raise ValueError(
            "refusing to bind witness service to a public or unspecified address"
        )
    return bind_address


def validate_tls_material(
    value: str,
    *,
    label: str,
    owner_uid: int,
    owner_gids: set[int],
    private: bool = False,
) -> Path:
    """Validate TLS files and their root-controlled, service-traversable parents."""
    path = Path(value)
    if not path.is_absolute() or path.is_symlink():
        raise ValueError(f"{label} path must be absolute and symlink-free")
    service_groups = {os.getegid(), *os.getgroups()}

    def can_access(mode: int, uid: int, gid: int, *, execute: bool) -> bool:
        owner_bit = 0o100 if execute else 0o400
        group_bit = 0o010 if execute else 0o040
        other_bit = 0o001 if execute else 0o004
        if uid == os.geteuid():
            return bool(mode & owner_bit)
        if gid in service_groups:
            return bool(mode & group_bit)
        return bool(mode & other_bit)

    try:
        if path.parent.resolve(strict=True) != path.parent:
            raise ValueError(f"{label} parent path must be canonical")
        current = Path("/")
        for component in path.parent.parts[1:]:
            current = current / component
            directory = current.lstat()
            writable = bool(directory.st_mode & 0o022)
            sticky = bool(directory.st_mode & stat.S_ISVTX)
            sticky_public_ancestor = writable and sticky
            if (
                not stat.S_ISDIR(directory.st_mode)
                or (directory.st_uid != 0 and not sticky_public_ancestor)
                or (writable and not sticky)
                or not can_access(
                    stat.S_IMODE(directory.st_mode),
                    directory.st_uid,
                    directory.st_gid,
                    execute=True,
                )
            ):
                raise ValueError(f"{label} parent directory custody or service traversal is unsafe")
        info = path.lstat()
    except OSError as exc:
        raise ValueError(f"{label} file or parent directory is unavailable") from exc
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != owner_uid
        or info.st_gid not in owner_gids
        or info.st_nlink != 1
        or info.st_mode & 0o022
        or not can_access(
            stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid, execute=False
        )
        or not 1 <= info.st_size <= 64 * 1024
        or (private and stat.S_IMODE(info.st_mode) != 0o600)
    ):
        raise ValueError(f"{label} file custody is unsafe")
    return path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", required=True)
    parser.add_argument("--host", required=True,
        help="Bind one loopback, RFC1918, ULA, or Tailscale interface address; never a public or wildcard address.")
    parser.add_argument("--port", type=int, default=9443)
    parser.add_argument("--tls-cert", required=True)
    parser.add_argument("--tls-key", required=True)
    parser.add_argument("--client-ca", required=True)
    parser.add_argument("--allowed-client-sha256", action="append", required=True)
    parser.add_argument("--tpm-index", type=lambda value:int(value,0))
    parser.add_argument("--tpm-tcti", default="device:/dev/tpmrm0")
    parser.add_argument("--tpm-index-auth-file")
    parser.add_argument("--tpm-extend-index", type=lambda value: int(value, 0))
    parser.add_argument("--tpm-extend-auth-file")
    parser.add_argument("--tpm-extend-device", default="/dev/tpmrm0")
    parser.add_argument("--tpm-event-journal-name", default="graph-checkpoint-tpm-events.sqlite3")
    args = parser.parse_args()
    if not Path(args.directory).is_absolute():
        parser.error("--directory must be an absolute path")
    counter_mode = args.tpm_index is not None or args.tpm_index_auth_file is not None
    extend_mode = args.tpm_extend_index is not None or args.tpm_extend_auth_file is not None
    if (args.tpm_index is None) != (args.tpm_index_auth_file is None):
        parser.error("--tpm-index and --tpm-index-auth-file must be supplied together")
    if (args.tpm_extend_index is None) != (args.tpm_extend_auth_file is None):
        parser.error("--tpm-extend-index and --tpm-extend-auth-file must be supplied together")
    if counter_mode and extend_mode:
        parser.error("choose one TPM guard mode: NV counter or NV Extend")
    if (Path(args.tpm_event_journal_name).name != args.tpm_event_journal_name
            or args.tpm_event_journal_name in ("", ".", "..")):
        parser.error("--tpm-event-journal-name must be a filename inside the witness directory")
    journal_path = Path(args.directory) / args.tpm_event_journal_name
    if args.tpm_extend_index is None and journal_path.exists():
        parser.error("TPM event journal exists; refusing startup without NV Extend mode")
    if not 1 <= args.port <= 65535:
        parser.error("invalid port")
    try:
        bind_address = validate_bind_address(args.host)
    except ValueError as exc:
        parser.error(str(exc))
    fingerprints = set()
    for value in args.allowed_client_sha256:
        normalized = value.lower().replace(":", "")
        if len(normalized) != 64 or any(c not in "0123456789abcdef" for c in normalized):
            parser.error("client certificate fingerprints must be SHA-256 hex")
        fingerprints.add(normalized)
    try:
        tls_cert_path = validate_tls_material(
            args.tls_cert, label="TLS server certificate",
            owner_uid=0, owner_gids={0, os.getegid()},
        )
        tls_key_path = validate_tls_material(
            args.tls_key, label="TLS server private key",
            owner_uid=os.geteuid(), owner_gids={0, os.getegid()}, private=True,
        )
        client_ca_path = validate_tls_material(
            args.client_ca, label="TLS client CA",
            owner_uid=0, owner_gids={0, os.getegid()},
        )
    except ValueError as exc:
        parser.error(str(exc))
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.load_cert_chain(str(tls_cert_path), str(tls_key_path))
    context.load_verify_locations(cafile=str(client_ca_path))
    context.verify_mode = ssl.CERT_REQUIRED

    authority = SQLiteWitnessAuthority(
        args.directory, allow_tpm_guard=args.tpm_index is not None
    )
    if args.tpm_index is not None:
        counter = TPM2ToolsNvCounter(args.tpm_index,
            lock_path=Path(args.directory)/"graph-witness-tpm-counter.lock",
            tcti=args.tpm_tcti, index_auth_file=args.tpm_index_auth_file)
        authority = TPMAnchoredSQLiteWitnessAuthority(authority, counter)
    elif args.tpm_extend_index is not None:
        guard = TPM2NVExtendGuard(
            args.tpm_extend_index, auth_file=args.tpm_extend_auth_file,
            device=args.tpm_extend_device,
        )
        journal = TPMEventJournal(journal_path, guard)
        authority = TPMEventJournalWitnessAuthority(authority, journal)
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = True
    server.authority = authority
    server.allowed_clients = fingerprints
    server.socket = context.wrap_socket(server.socket, server_side=True)
    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
