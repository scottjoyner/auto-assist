"""Hermetic tests for the pure helpers behind reconciliation secret generation.

Complements ``test_reconciliation_secret_generator.py`` by verifying the
cryptographic/encoding invariants that the end-to-end generator test does not
assert: token entropy and URL-safety, Ed25519 keypair validity with a sign /
verify roundtrip, manifest fingerprint correctness, and the exclusive-write
guard.  Everything runs against ``tmp_path``; no network or services are used.
"""
from __future__ import annotations

import hashlib
import importlib.util
import stat
from pathlib import Path

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "generate_reconciliation_secrets_hermetic",
    ROOT / "scripts" / "generate-reconciliation-secrets.py",
)
assert SPEC is not None and SPEC.loader is not None
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)


def _env_values(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key] = value
    return values


def _public_pem(private_key: Ed25519PrivateKey) -> bytes:
    return private_key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )


# ─── _token (pure helper) ───────────────────────────────────────────────────

def test_token_is_urlsafe_and_high_entropy() -> None:
    token = module._token()
    assert isinstance(token, str)
    assert len(token) >= 48
    assert all(character.isalnum() or character in "-_" for character in token)
    assert "=" not in token  # urlsafe base64 without padding


def test_token_calls_are_distinct() -> None:
    tokens = {module._token() for _ in range(64)}
    assert len(tokens) == 64


# ─── generated keypairs ────────────────────────────────────────────────────

def test_keypairs_are_valid_ed25519_and_public_keys_match(tmp_path: Path) -> None:
    result = module.generate(tmp_path / "secrets")
    values = _env_values(Path(result["environment_file"]))

    for stem in ("ASSISTX_EXECUTOR", "ASSISTX_RUNTIME_PROJECTION"):
        private_path = Path(values[f"{stem}_PRIVATE_KEY_FILE"])
        public_path = Path(values[f"{stem}_PUBLIC_KEY_FILE"])

        private_key = serialization.load_pem_private_key(
            private_path.read_bytes(), password=None
        )
        assert isinstance(private_key, Ed25519PrivateKey)
        assert public_path.read_bytes() == _public_pem(private_key)


def test_keypairs_sign_and_verify(tmp_path: Path) -> None:
    result = module.generate(tmp_path / "secrets")
    values = _env_values(Path(result["environment_file"]))

    for stem in ("ASSISTX_EXECUTOR", "ASSISTX_RUNTIME_PROJECTION"):
        private_key = serialization.load_pem_private_key(
            Path(values[f"{stem}_PRIVATE_KEY_FILE"]).read_bytes(), password=None
        )
        assert isinstance(private_key, Ed25519PrivateKey)
        message = b"assistx-reconciliation-hermetic"
        signature = private_key.sign(message)
        private_key.public_key().verify(signature, message)
        with pytest.raises(InvalidSignature):
            private_key.public_key().verify(signature, b"tampered-message")


def test_manifest_fingerprints_match_public_key_bytes(tmp_path: Path) -> None:
    result = module.generate(tmp_path / "secrets")
    values = _env_values(Path(result["environment_file"]))
    manifest = result["metadata"]

    for stem, entry in (
        ("ASSISTX_EXECUTOR", "executor"),
        ("ASSISTX_RUNTIME_PROJECTION", "runtime_projection"),
    ):
        public_path = Path(values[f"{stem}_PUBLIC_KEY_FILE"])
        record = manifest["keypairs"][entry]
        assert record["algorithm"] == "Ed25519"
        assert record["public_key_file"] == str(public_path.resolve())
        assert record["public_key_sha256"] == hashlib.sha256(
            public_path.read_bytes()
        ).hexdigest()


def test_env_credential_relationships_are_consistent(tmp_path: Path) -> None:
    result = module.generate(tmp_path / "secrets")
    values = _env_values(Path(result["environment_file"]))

    assert values["BASIC_AUTH_USER"] == "reconciliation-admin"
    assert values["AUTO_ROUTER_ASSISTX_BASIC_AUTH_USER"] == values["BASIC_AUTH_USER"]
    assert values["AUTO_ROUTER_ASSISTX_BASIC_AUTH_PASS"] == values["BASIC_AUTH_PASS"]
    assert values["WS_AUTH_REQUIRED"] == "1"
    assert len(values["WS_AUTH_TOKEN"]) >= 48
    assert values["RECONCILIATION_ASSISTX_NETWORK"] == "assistx_reconciliation_shared"


# ─── _write_exclusive (pure-ish filesystem helper) ─────────────────────────

def test_write_exclusive_refuses_to_overwrite(tmp_path: Path) -> None:
    target = tmp_path / "credential.txt"
    module._write_exclusive(target, b"first", 0o600)

    assert target.read_bytes() == b"first"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    with pytest.raises(FileExistsError):
        module._write_exclusive(target, b"second", 0o600)
    assert target.read_bytes() == b"first"  # original bytes untouched


def test_write_exclusive_removes_partial_file_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "partial.txt"

    class _FailingHandle:
        def __enter__(self) -> "_FailingHandle":
            return self

        def __exit__(self, *args: object) -> bool:
            return False

        def write(self, data: bytes) -> None:
            raise OSError("simulated disk full")

        def flush(self) -> None:
            pass

        def fileno(self) -> int:
            return 0

    monkeypatch.setattr(module.os, "fdopen", lambda *args, **kwargs: _FailingHandle())
    with pytest.raises(OSError, match="simulated disk full"):
        module._write_exclusive(target, b"data", 0o600)
    assert not target.exists()  # partial file cleaned up
