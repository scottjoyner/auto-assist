from __future__ import annotations

import hashlib
import ipaddress
import os
import shutil
import ssl
import threading
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.rsa import generate_private_key
from cryptography.x509.oid import NameOID

from assistx.attempt_witness_service import (
    FileBackedAttemptWitness,
    WitnessServiceError,
    make_handler,
)
from assistx.inference_attempt_ledger import AttemptDenied
from assistx.inference_attempt_witness_http import HttpAttemptWitness


CLIENT_ID = "assistx-test-broker"
AUTHORITY_ID = "test-authority-20261208"


def _tls_files(directory: Path) -> tuple[Path, Path]:
    key = generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_path = directory / "witness-ca.pem"
    key_path = directory / "witness-tls-key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    ))
    os.chmod(cert_path, 0o644)
    os.chmod(key_path, 0o600)
    return cert_path, key_path


def _start_server(store, secret: bytes, cert: Path, tls_key: Path):
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0), make_handler(store, {CLIENT_ID: secret})
    )
    server.daemon_threads = True
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(str(cert), str(tls_key))
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _provision(tmp_path: Path):
    os.chmod(tmp_path, 0o700)
    db = tmp_path / "witness.db"
    journal = tmp_path / "journal.jsonl"
    private = Ed25519PrivateKey.generate()
    initial_root = hashlib.sha256(b"empty-attempt-ledger-state").hexdigest()
    FileBackedAttemptWitness.provision(
        db_path=db,
        journal_path=journal,
        authority_id=AUTHORITY_ID,
        initial_root=initial_root,
        private_key=private,
        require_external_journal=False,
    )
    secret = os.urandom(32)
    store = FileBackedAttemptWitness(
        db_path=db,
        journal_path=journal,
        authority_id=AUTHORITY_ID,
        private_key=private,
        client_secrets={CLIENT_ID: secret},
        require_external_journal=False,
    )
    return db, journal, private, initial_root, secret, store


def _client(tmp_path: Path, port: int, secret: bytes, ca: Path) -> HttpAttemptWitness:
    secret_file = tmp_path / "client.secret"
    secret_file.write_bytes(secret)
    os.chmod(secret_file, 0o600)
    return HttpAttemptWitness(
        base_url=f"https://127.0.0.1:{port}",
        client_id=CLIENT_ID,
        secret_file=secret_file,
        ca_file=ca,
    )


def test_http_attempt_witness_signed_read_advance_and_cas(tmp_path, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:1")
    db, journal, private, root0, secret, store = _provision(tmp_path)
    cert, tls_key = _tls_files(tmp_path)
    server, thread = _start_server(store, secret, cert, tls_key)
    client = _client(tmp_path, server.server_address[1], secret, cert)
    try:
        first = client.read(AUTHORITY_ID, "1" * 64)
        assert first.generation == 0
        assert first.root == root0
        private.public_key().verify(first.signature, first.message())

        root1 = hashlib.sha256(b"attempt-ledger-state-1").hexdigest()
        advanced = client.advance(AUTHORITY_ID, 0, root0, root1, "2" * 64)
        assert advanced.generation == 1
        assert advanced.root == root1
        private.public_key().verify(advanced.signature, advanced.message())

        current = client.read(AUTHORITY_ID, "3" * 64)
        assert current.generation == 1
        assert current.root == root1
        private.public_key().verify(current.signature, current.message())

        checkpoint = client.advance(AUTHORITY_ID, 1, root1, root1, "a" * 64)
        assert checkpoint.generation == 2
        assert checkpoint.root == root1
        private.public_key().verify(checkpoint.signature, checkpoint.message())

        with pytest.raises(AttemptDenied):
            client.advance(AUTHORITY_ID, 0, root0, hashlib.sha256(b"wrong").hexdigest(), "4" * 64)
    finally:
        client.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_http_attempt_witness_rejects_wrong_client_secret(tmp_path):
    _db, _journal, _private, _root, secret, store = _provision(tmp_path)
    cert, tls_key = _tls_files(tmp_path)
    server, thread = _start_server(store, secret, cert, tls_key)
    wrong_secret = os.urandom(32)
    client = _client(tmp_path, server.server_address[1], wrong_secret, cert)
    try:
        with pytest.raises(AttemptDenied):
            client.read(AUTHORITY_ID, "5" * 64)
    finally:
        client.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_witness_journal_detects_database_rollback(tmp_path):
    db, journal, private, _root0, _secret, store = _provision(tmp_path)
    backup = tmp_path / "witness-before-advance.db"
    shutil.copy2(db, backup)
    root1 = hashlib.sha256(b"attempt-ledger-state-1").hexdigest()
    store.advance(AUTHORITY_ID, 0, store._root, root1, "6" * 64)
    # Restoring only the local DB leaves the separately stored signed journal ahead.
    shutil.copy2(backup, db)
    with pytest.raises(WitnessServiceError, match="journal_database_state_mismatch"):
        FileBackedAttemptWitness(
            db_path=db,
            journal_path=journal,
            authority_id=AUTHORITY_ID,
            private_key=private,
            client_secrets={CLIENT_ID: os.urandom(32)},
            require_external_journal=False,
        )


def test_witness_service_requires_external_journal_in_strict_mode(tmp_path):
    db, journal, private, root0, _secret, _store = _provision(tmp_path)
    with pytest.raises(WitnessServiceError, match="external_witness_journal_required"):
        FileBackedAttemptWitness(
            db_path=db,
            journal_path=journal,
            authority_id=AUTHORITY_ID,
            private_key=private,
            client_secrets={CLIENT_ID: os.urandom(32)},
            require_external_journal=True,
        )


def test_http_attempt_witness_requires_https_and_private_client_secret(tmp_path):
    ca, _tls_key = _tls_files(tmp_path)
    secret_file = tmp_path / "client.secret"
    secret_file.write_bytes(os.urandom(32))
    os.chmod(secret_file, 0o600)
    with pytest.raises(AttemptDenied, match="https_url_required"):
        HttpAttemptWitness(
            base_url="http://127.0.0.1:18777",
            client_id=CLIENT_ID,
            secret_file=secret_file,
            ca_file=ca,
        )
    os.chmod(secret_file, 0o644)
    with pytest.raises(AttemptDenied, match="custody_invalid"):
        HttpAttemptWitness(
            base_url="https://127.0.0.1:18777",
            client_id=CLIENT_ID,
            secret_file=secret_file,
            ca_file=ca,
        )


def test_witness_rejects_replayed_advance_nonce(tmp_path):
    _db, _journal, _private, root0, _secret, store = _provision(tmp_path)
    root1 = hashlib.sha256(b"replay-root-1").hexdigest()
    root2 = hashlib.sha256(b"replay-root-2").hexdigest()
    store.advance(AUTHORITY_ID, 0, root0, root1, "7" * 64)
    with pytest.raises(WitnessServiceError, match="state_or_nonce_conflict"):
        store.advance(AUTHORITY_ID, 1, root1, root2, "7" * 64)


def test_witness_journal_tampering_is_detected(tmp_path):
    db, journal, private, root0, _secret, store = _provision(tmp_path)
    root1 = hashlib.sha256(b"tamper-root-1").hexdigest()
    store.advance(AUTHORITY_ID, 0, root0, root1, "8" * 64)
    raw = bytearray(journal.read_bytes())
    raw[-3] = ord("A") if raw[-3] != ord("A") else ord("B")
    journal.write_bytes(raw)
    with pytest.raises(WitnessServiceError):
        FileBackedAttemptWitness(
            db_path=db,
            journal_path=journal,
            authority_id=AUTHORITY_ID,
            private_key=private,
            client_secrets={CLIENT_ID: os.urandom(32)},
            require_external_journal=False,
        )


def test_witness_journal_rollback_is_detected(tmp_path):
    db, journal, private, root0, _secret, store = _provision(tmp_path)
    initial_journal = journal.read_bytes()
    root1 = hashlib.sha256(b"journal-rollback-root-1").hexdigest()
    store.advance(AUTHORITY_ID, 0, root0, root1, "9" * 64)
    journal.write_bytes(initial_journal)
    with pytest.raises(WitnessServiceError, match="journal_database_state_mismatch"):
        FileBackedAttemptWitness(
            db_path=db,
            journal_path=journal,
            authority_id=AUTHORITY_ID,
            private_key=private,
            client_secrets={CLIENT_ID: os.urandom(32)},
            require_external_journal=False,
        )
