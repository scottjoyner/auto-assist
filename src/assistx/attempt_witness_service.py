"""Standalone HTTPS monotonic witness service for AssistX inference attempts.

This service is intentionally separate from the AssistX API and Auto-Router.
It keeps a local SQLite state plus a signed, hash-chained journal on a required
external filesystem. The journal detects rollback of the witness DB alone; it
is not a hardware/WORM anchor and does not by itself establish independent
administrative custody.
"""
from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import hmac
import json
import os
import re
import sqlite3
import ssl
import stat
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from dataclasses import dataclass

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

@dataclass(frozen=True)
class WitnessStatement:
    authority_id: str
    generation: int
    root: str
    nonce: str
    signature: bytes

    def message(self) -> bytes:
        return json.dumps(
            ["assistx-attempt-witness-v1", self.authority_id,
             self.generation, self.root, self.nonce],
            separators=(",", ":"), ensure_ascii=False,
        ).encode("utf-8")

_ZERO_HASH = "0" * 64
_MAX_JOURNAL_BYTES = 64 * 1024 * 1024
_MAX_REQUEST_BYTES = 8192
_DB_SCHEMA = """
CREATE TABLE witness_state (
    id INTEGER PRIMARY KEY CHECK(id=1),
    authority_id TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK(generation >= 0),
    root TEXT NOT NULL
);
"""


class WitnessServiceError(RuntimeError):
    def __init__(self, message: str, status_code: int = 503):
        super().__init__(message)
        self.status_code = status_code


def _canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def _strict_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def _validate_authority_id(value: Any) -> str:
    if (type(value) is not str or not 1 <= len(value) <= 160
            or any(char.isspace() for char in value)):
        raise WitnessServiceError("authority_id_invalid", 400)
    return value


def _validate_root(value: Any) -> str:
    if type(value) is not str or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise WitnessServiceError("root_invalid", 400)
    return value


def _validate_nonce(value: Any, *, provision: bool = False) -> str:
    if provision and value == "provision":
        return value
    if type(value) is not str or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise WitnessServiceError("nonce_invalid", 400)
    return value


def _record_core(authority_id: str, generation: int, root: str,
                 previous_hash: str, nonce: str, timestamp_ms: int) -> dict[str, Any]:
    return {
        "authority_id": authority_id,
        "generation": generation,
        "root": root,
        "previous_hash": previous_hash,
        "nonce": nonce,
        "timestamp_ms": timestamp_ms,
    }


def _record_hash(core: dict[str, Any]) -> str:
    return hashlib.sha256(
        b"assistx-attempt-witness-journal-v1\0" + _canonical(core)
    ).hexdigest()


def _record_signature_message(record_hash: str) -> bytes:
    return b"assistx-attempt-witness-journal-signature-v1\0" + record_hash.encode("ascii")


def _private_file(path: Path, *, maximum: int = 64 * 1024) -> bytes:
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_mode & 0o077 or info.st_nlink != 1
                or not 1 <= info.st_size <= maximum):
            raise WitnessServiceError("private_file_custody_invalid", 503)
        raw = path.read_bytes()
        if len(raw) != info.st_size:
            raise WitnessServiceError("private_file_size_changed", 503)
        return raw
    except WitnessServiceError:
        raise
    except OSError as exc:
        raise WitnessServiceError("private_file_unavailable", 503) from exc


def load_private_key(path: Path) -> Ed25519PrivateKey:
    try:
        key = serialization.load_pem_private_key(_private_file(path), password=None)
    except Exception as exc:
        raise WitnessServiceError("witness_signing_key_invalid", 503) from exc
    if not isinstance(key, Ed25519PrivateKey):
        raise WitnessServiceError("witness_signing_key_type_invalid", 503)
    return key


def _append_all(fd: int, raw: bytes) -> None:
    view = memoryview(raw)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short journal write")
        view = view[written:]


class FileBackedAttemptWitness:
    """Atomic compare-and-advance with a separately stored signed journal."""

    def __init__(
        self,
        *,
        db_path: Path,
        journal_path: Path,
        authority_id: str,
        private_key: Ed25519PrivateKey,
        client_secrets: dict[str, bytes],
        require_external_journal: bool = True,
    ) -> None:
        self.db_path = Path(db_path)
        self.journal_path = Path(journal_path)
        self.authority_id = _validate_authority_id(authority_id)
        if not isinstance(private_key, Ed25519PrivateKey):
            raise WitnessServiceError("witness_signing_key_required")
        if type(require_external_journal) is not bool:
            raise WitnessServiceError("external_journal_policy_invalid")
        if not client_secrets or any(
            type(key) is not str or re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", key) is None
            or type(value) is not bytes or len(value) < 32
            for key, value in client_secrets.items()
        ):
            raise WitnessServiceError("witness_clients_invalid")
        self.private_key = private_key
        self.client_secrets = dict(client_secrets)
        self._lock = threading.RLock()
        self._hold: str | None = None
        self._used_nonces: set[str] = set()
        self._generation = -1
        self._root = ""
        self._head_hash = _ZERO_HASH
        self._validate_paths(require_external_journal)
        self._load_and_verify_state()

    def _validate_paths(self, require_external_journal: bool) -> None:
        if not self.db_path.is_absolute() or not self.journal_path.is_absolute():
            raise WitnessServiceError("absolute_witness_paths_required")
        try:
            db_parent = self.db_path.parent.lstat()
            db_info = self.db_path.lstat()
            journal_parent = self.journal_path.parent.lstat()
            journal_info = self.journal_path.lstat()
            if (not stat.S_ISDIR(db_parent.st_mode) or db_parent.st_uid != os.geteuid()
                    or db_parent.st_mode & 0o077
                    or not stat.S_ISREG(db_info.st_mode) or db_info.st_uid != os.geteuid()
                    or db_info.st_mode & 0o077 or db_info.st_nlink != 1
                    or not stat.S_ISDIR(journal_parent.st_mode)
                    or journal_parent.st_uid != os.geteuid()
                    or journal_parent.st_mode & 0o022
                    or not stat.S_ISREG(journal_info.st_mode)
                    or journal_info.st_uid != os.geteuid()
                    or journal_info.st_mode & 0o022 or journal_info.st_nlink != 1
                    or not journal_info.st_mode & stat.S_IWUSR
                    or journal_info.st_size <= 0
                    or journal_info.st_size > _MAX_JOURNAL_BYTES):
                raise WitnessServiceError("witness_storage_custody_invalid")
            if require_external_journal and db_info.st_dev == journal_info.st_dev:
                raise WitnessServiceError("external_witness_journal_required")
        except WitnessServiceError:
            raise
        except OSError as exc:
            raise WitnessServiceError("witness_storage_unavailable") from exc

    def _load_and_verify_state(self) -> None:
        try:
            raw = self.journal_path.read_bytes()
            if not raw or len(raw) > _MAX_JOURNAL_BYTES or not raw.endswith(b"\n"):
                raise WitnessServiceError("witness_journal_invalid")
            previous_hash = _ZERO_HASH
            expected_generation = 0
            used: set[str] = set()
            head_root: str | None = None
            for line in raw.splitlines():
                record = json.loads(line, object_pairs_hook=_strict_object)
                expected_keys = {
                    "authority_id", "generation", "root", "previous_hash",
                    "nonce", "timestamp_ms", "record_hash", "signature",
                }
                if not isinstance(record, dict) or set(record) != expected_keys:
                    raise WitnessServiceError("witness_journal_record_invalid")
                core = {key: record[key] for key in (
                    "authority_id", "generation", "root", "previous_hash", "nonce", "timestamp_ms"
                )}
                authority = _validate_authority_id(core["authority_id"])
                generation = core["generation"]
                root = _validate_root(core["root"])
                nonce = _validate_nonce(core["nonce"], provision=(expected_generation == 0))
                timestamp = core["timestamp_ms"]
                if (authority != self.authority_id or type(generation) is not int
                        or generation != expected_generation or generation >= 2**63
                        or core["previous_hash"] != previous_hash
                        or type(timestamp) is not int or timestamp <= 0):
                    raise WitnessServiceError("witness_journal_sequence_invalid")
                if (generation == 0 and nonce != "provision") or (generation > 0 and nonce == "provision"):
                    raise WitnessServiceError("witness_journal_nonce_invalid")
                if generation > 0 and nonce in used:
                    raise WitnessServiceError("witness_journal_nonce_replayed")
                digest = _record_hash(core)
                if record["record_hash"] != digest:
                    raise WitnessServiceError("witness_journal_hash_invalid")
                signature = base64.b64decode(record["signature"], validate=True)
                self.private_key.public_key().verify(
                    signature, _record_signature_message(digest)
                )
                if generation > 0:
                    used.add(nonce)
                previous_hash = digest
                head_root = root
                expected_generation += 1
            with sqlite3.connect(
                "file:" + str(self.db_path) + "?mode=rw", uri=True, timeout=2,
            ) as conn:
                conn.execute("PRAGMA query_only=ON")
                row = conn.execute(
                    "SELECT authority_id,generation,root FROM witness_state WHERE id=1"
                ).fetchone()
            if (row is None or row[0] != self.authority_id
                    or type(row[1]) is not int or row[1] != expected_generation - 1
                    or row[2] != head_root):
                raise WitnessServiceError("witness_journal_database_state_mismatch")
            self._generation = row[1]
            self._root = row[2]
            self._head_hash = previous_hash
            self._used_nonces = used
        except WitnessServiceError:
            raise
        except Exception as exc:
            raise WitnessServiceError("witness_startup_verification_failed") from exc

    @classmethod
    def provision(
        cls,
        *,
        db_path: Path,
        journal_path: Path,
        authority_id: str,
        initial_root: str,
        private_key: Ed25519PrivateKey,
        require_external_journal: bool = True,
    ) -> None:
        db_path, journal_path = Path(db_path), Path(journal_path)
        authority_id = _validate_authority_id(authority_id)
        initial_root = _validate_root(initial_root)
        if not db_path.is_absolute() or not journal_path.is_absolute():
            raise WitnessServiceError("absolute_witness_paths_required")
        if not isinstance(private_key, Ed25519PrivateKey):
            raise WitnessServiceError("witness_signing_key_required")
        if db_path.exists() or journal_path.exists():
            raise WitnessServiceError("witness_provision_no_overwrite")
        try:
            db_parent = db_path.parent.lstat()
            journal_parent = journal_path.parent.lstat()
            if (not stat.S_ISDIR(db_parent.st_mode) or db_parent.st_uid != os.geteuid()
                    or db_parent.st_mode & 0o077
                    or not stat.S_ISDIR(journal_parent.st_mode)
                    or journal_parent.st_uid != os.geteuid()
                    or journal_parent.st_mode & 0o022):
                raise WitnessServiceError("witness_provision_directory_custody_invalid")
            if require_external_journal and db_parent.st_dev == journal_parent.st_dev:
                raise WitnessServiceError("external_witness_journal_required")
            old_umask = os.umask(0o177)
            try:
                conn = sqlite3.connect(db_path, isolation_level=None, timeout=2)
                try:
                    conn.execute("PRAGMA journal_mode=DELETE")
                    conn.execute("PRAGMA synchronous=FULL")
                    conn.executescript(_DB_SCHEMA)
                    conn.execute(
                        "INSERT INTO witness_state(id,authority_id,generation,root) VALUES(1,?,0,?)",
                        (authority_id, initial_root),
                    )
                    conn.execute("PRAGMA wal_checkpoint(FULL)")
                finally:
                    conn.close()
            finally:
                os.umask(old_umask)
            os.chmod(db_path, 0o600)
            core = _record_core(authority_id, 0, initial_root, _ZERO_HASH,
                                "provision", int(time.time() * 1000))
            digest = _record_hash(core)
            signature = private_key.sign(_record_signature_message(digest))
            record = {
                **core,
                "record_hash": digest,
                "signature": base64.b64encode(signature).decode("ascii"),
            }
            raw = _canonical(record) + b"\n"
            fd = os.open(
                journal_path,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
            )
            try:
                _append_all(fd, raw)
                os.fsync(fd)
            finally:
                os.close(fd)
            dir_fd = os.open(journal_path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except WitnessServiceError:
            raise
        except Exception as exc:
            raise WitnessServiceError("witness_provision_failed") from exc

    def _check_ready(self) -> None:
        if self._hold is not None:
            raise WitnessServiceError("witness_authority_held")

    def _sign(self, generation: int, root: str, nonce: str) -> WitnessStatement:
        unsigned = WitnessStatement(self.authority_id, generation, root, nonce, b"")
        return WitnessStatement(
            self.authority_id, generation, root, nonce,
            self.private_key.sign(unsigned.message()),
        )

    def read(self, authority_id: str, nonce: str) -> WitnessStatement:
        authority_id = _validate_authority_id(authority_id)
        nonce = _validate_nonce(nonce)
        with self._lock:
            self._check_ready()
            if authority_id != self.authority_id:
                raise WitnessServiceError("witness_authority_mismatch", 409)
            try:
                with sqlite3.connect(
                    "file:" + str(self.db_path) + "?mode=rw", uri=True, timeout=2,
                ) as conn:
                    row = conn.execute(
                        "SELECT authority_id,generation,root FROM witness_state WHERE id=1"
                    ).fetchone()
            except sqlite3.Error as exc:
                self._hold = "database unavailable"
                raise WitnessServiceError("witness_database_unavailable") from exc
            if row != (self.authority_id, self._generation, self._root):
                self._hold = "database diverged from signed journal"
                raise WitnessServiceError("witness_database_state_mismatch")
            return self._sign(self._generation, self._root, nonce)

    def advance(
        self, authority_id: str, expected_generation: int,
        expected_root: str, next_root: str, nonce: str,
    ) -> WitnessStatement:
        authority_id = _validate_authority_id(authority_id)
        expected_root, next_root = _validate_root(expected_root), _validate_root(next_root)
        nonce = _validate_nonce(nonce)
        if (type(expected_generation) is not int or not 0 <= expected_generation < 2**63 - 1
                or next_root == expected_root):
            raise WitnessServiceError("witness_generation_or_root_invalid", 400)
        with self._lock:
            self._check_ready()
            if authority_id != self.authority_id:
                raise WitnessServiceError("witness_authority_mismatch", 409)
            try:
                conn = sqlite3.connect(
                    "file:" + str(self.db_path) + "?mode=rw", uri=True,
                    isolation_level=None, timeout=2,
                )
                try:
                    conn.execute("PRAGMA synchronous=FULL")
                    conn.execute("BEGIN IMMEDIATE")
                    row = conn.execute(
                        "SELECT authority_id,generation,root FROM witness_state WHERE id=1"
                    ).fetchone()
                    if row != (self.authority_id, expected_generation, expected_root):
                        raise WitnessServiceError("witness_compare_and_advance_conflict", 409)
                    if (self._generation != expected_generation or self._root != expected_root
                            or nonce in self._used_nonces):
                        raise WitnessServiceError("witness_state_or_nonce_conflict", 409)
                    generation = expected_generation + 1
                    core = _record_core(
                        self.authority_id, generation, next_root, self._head_hash,
                        nonce, int(time.time() * 1000),
                    )
                    digest = _record_hash(core)
                    signature = self.private_key.sign(_record_signature_message(digest))
                    record = {
                        **core,
                        "record_hash": digest,
                        "signature": base64.b64encode(signature).decode("ascii"),
                    }
                    raw = _canonical(record) + b"\n"
                    fd = os.open(
                        self.journal_path,
                        os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW,
                    )
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX)
                        _append_all(fd, raw)
                        os.fsync(fd)
                    finally:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                        os.close(fd)
                    conn.execute(
                        "UPDATE witness_state SET generation=?,root=? WHERE id=1",
                        (generation, next_root),
                    )
                    conn.execute("COMMIT")
                    self._generation = generation
                    self._root = next_root
                    self._head_hash = digest
                    self._used_nonces.add(nonce)
                    return self._sign(generation, next_root, nonce)
                except WitnessServiceError:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise
                except Exception as exc:
                    self._hold = "journal append or database commit uncertain"
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise WitnessServiceError("witness_advance_uncertain") from exc
                finally:
                    conn.close()
            except WitnessServiceError:
                raise
            except Exception as exc:
                self._hold = "database transaction unavailable"
                raise WitnessServiceError("witness_database_unavailable") from exc


def make_handler(store: FileBackedAttemptWitness, client_secrets: dict[str, bytes]):
    class Handler(BaseHTTPRequestHandler):
        server_version = "AssistXAttemptWitness/1"
        sys_version = ""

        def log_message(self, _format: str, *_args: Any) -> None:
            return

        def _reply(self, status: int, value: dict[str, Any]) -> None:
            raw = _canonical(value)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self) -> None:
            if self.path not in {
                "/v1/attempt-witness/read", "/v1/attempt-witness/advance"
            }:
                self._reply(404, {"detail": "not_found"})
                return
            try:
                if (self.headers.get("Transfer-Encoding") is not None
                        or self.headers.get_content_type() != "application/json"):
                    raise WitnessServiceError("request_framing_invalid", 400)
                length = int(self.headers.get("Content-Length", "0"))
                if not 1 <= length <= _MAX_REQUEST_BYTES:
                    raise WitnessServiceError("request_size_invalid", 400)
                body = self.rfile.read(length)
                if len(body) != length:
                    raise WitnessServiceError("request_body_incomplete", 400)
                client_id = self.headers.get("X-Witness-Client", "")
                timestamp = self.headers.get("X-Witness-Timestamp", "")
                nonce = self.headers.get("X-Witness-Nonce", "")
                supplied = self.headers.get("X-Witness-Auth", "")
                secret = client_secrets.get(client_id)
                if secret is None or not timestamp.isdigit() or abs(int(time.time()) - int(timestamp)) > 30:
                    raise WitnessServiceError("witness_client_auth_invalid", 401)
                nonce = _validate_nonce(nonce)
                digest = hashlib.sha256(body).hexdigest()
                message = "\n".join((
                    "assistx-attempt-witness-http-v1", "POST", self.path,
                    client_id, timestamp, nonce, digest,
                )).encode("utf-8")
                expected = hmac.new(secret, message, hashlib.sha256).hexdigest()
                if not hmac.compare_digest(supplied, expected):
                    raise WitnessServiceError("witness_client_auth_invalid", 401)
                payload = json.loads(body, object_pairs_hook=_strict_object)
                expected_fields = (
                    {"authority_id", "nonce"} if self.path.endswith("/read")
                    else {"authority_id", "expected_generation", "expected_root", "next_root", "nonce"}
                )
                if (not isinstance(payload, dict) or set(payload) != expected_fields
                        or payload.get("nonce") != nonce):
                    raise WitnessServiceError("witness_request_binding_invalid", 400)
                if self.path.endswith("/read"):
                    statement = store.read(payload.get("authority_id"), nonce)
                else:
                    statement = store.advance(
                        payload.get("authority_id"), payload.get("expected_generation"),
                        payload.get("expected_root"), payload.get("next_root"), nonce,
                    )
                self._reply(200, {
                    "authority_id": statement.authority_id,
                    "generation": statement.generation,
                    "root": statement.root,
                    "nonce": statement.nonce,
                    "signature": base64.b64encode(statement.signature).decode("ascii"),
                })
            except WitnessServiceError as exc:
                self._reply(exc.status_code, {"detail": str(exc)})
            except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
                self._reply(400, {"detail": "request_json_invalid"})
            except Exception:
                self._reply(503, {"detail": "witness_service_unavailable"})

    return Handler


def serve(
    *, store: FileBackedAttemptWitness, client_id: str,
    host: str, port: int, certificate: Path, private_key_file: Path,
) -> None:
    if type(client_id) is not str or client_id not in store.client_secrets:
        raise WitnessServiceError("witness_client_not_provisioned")
    server = ThreadingHTTPServer((host, port), make_handler(store, store.client_secrets))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(str(certificate), str(private_key_file))
    server.socket = context.wrap_socket(server.socket, server_side=True)
    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        server.server_close()


def _load_client_secret(path: Path) -> bytes:
    raw = _private_file(path, maximum=4096)
    if len(raw) < 32:
        raise WitnessServiceError("witness_client_secret_invalid")
    return raw


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    provision = sub.add_parser("provision")
    provision.add_argument("--db", type=Path, required=True)
    provision.add_argument("--journal", type=Path, required=True)
    provision.add_argument("--authority-id", required=True)
    provision.add_argument("--initial-root", required=True)
    provision.add_argument("--signing-key", type=Path, required=True)
    provision.add_argument("--allow-same-filesystem", action="store_true")
    run = sub.add_parser("serve")
    run.add_argument("--db", type=Path, required=True)
    run.add_argument("--journal", type=Path, required=True)
    run.add_argument("--authority-id", required=True)
    run.add_argument("--signing-key", type=Path, required=True)
    run.add_argument("--client-id", required=True)
    run.add_argument("--client-secret", type=Path, required=True)
    run.add_argument("--certificate", type=Path, required=True)
    run.add_argument("--tls-key", type=Path, required=True)
    run.add_argument("--host", default="127.0.0.1")
    run.add_argument("--port", type=int, default=18777)
    run.add_argument("--allow-same-filesystem", action="store_true")
    args = parser.parse_args()
    key = load_private_key(args.signing_key)
    if args.command == "provision":
        FileBackedAttemptWitness.provision(
            db_path=args.db, journal_path=args.journal, authority_id=args.authority_id,
            initial_root=args.initial_root, private_key=key,
            require_external_journal=not args.allow_same_filesystem,
        )
        return
    secret = _load_client_secret(args.client_secret)
    _private_file(args.tls_key)
    try:
        cert_info = args.certificate.lstat()
        if (not stat.S_ISREG(cert_info.st_mode) or cert_info.st_uid != os.geteuid()
                or cert_info.st_mode & 0o022
                or cert_info.st_size <= 0 or cert_info.st_size > 1024 * 1024):
            raise WitnessServiceError("witness_tls_certificate_invalid")
    except OSError as exc:
        raise WitnessServiceError("witness_tls_certificate_unavailable") from exc
    store = FileBackedAttemptWitness(
        db_path=args.db, journal_path=args.journal, authority_id=args.authority_id,
        private_key=key, client_secrets={args.client_id: secret},
        require_external_journal=not args.allow_same_filesystem,
    )
    serve(
        store=store, client_id=args.client_id,
        host=args.host, port=args.port, certificate=args.certificate,
        private_key_file=args.tls_key,
    )


if __name__ == "__main__":
    main()
