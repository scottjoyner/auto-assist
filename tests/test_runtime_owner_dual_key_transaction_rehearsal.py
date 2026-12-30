from __future__ import annotations

import base64
import hashlib
import json
import os
import sqlite3
import stat
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import runtime_owner_dual_key_receipt as approval  # noqa: E402
import runtime_owner_dual_key_transaction_rehearsal as transaction  # noqa: E402

ROSTER_HASH = hashlib.sha256(b"synthetic-required-roster-epoch-1").hexdigest()
NOW_MS = 1_800_000_000_000


def manifest(*, generation=901, expected=900, approval_id="approval-tranche3-01"):
    payload = {
        "approved_by": "synthetic-owner-fixture",
        "approval_id": approval_id,
        "generation": generation,
        "expected_current_generation": expected,
    }
    return SimpleNamespace(
        payload=payload,
        checksum=hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
    )


def sign(private_key, message):
    return base64.urlsafe_b64encode(private_key.sign(message)).decode().rstrip("=")


def signed_receipt(item, owner, security, *, now_ms=NOW_MS, nonce="a" * 32):
    receipt = {
        "schema_version": approval.SCHEMA,
        "scope": approval.SCOPE,
        "signature_algorithm": "Ed25519",
        "owner_signature_key_id": approval.OWNER_KEY_ID,
        "security_signature_key_id": approval.SECURITY_KEY_ID,
        "approved_by": item.payload["approved_by"],
        "witnessed_by": "synthetic-independent-security-fixture",
        "approval_id": item.payload["approval_id"],
        "manifest_checksum": item.checksum,
        "required_roster_sha256": ROSTER_HASH,
        "generation": item.payload["generation"],
        "expected_current_generation": item.payload["expected_current_generation"],
        "issued_at_ms": now_ms - 1000,
        "expires_at_ms": now_ms + 120_000,
        "nonce": nonce,
    }
    message = approval.signing_message(receipt)
    receipt["owner_signature"] = sign(owner, message)
    receipt["security_signature"] = sign(security, message)
    return receipt
def _write_public_anchor(path, private_key):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(
        private_key.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    )
    path.chmod(0o644)


def _install_root_metadata_shim(monkeypatch):
    """Emulate root-owned fstat metadata; not an actual root-owned filesystem."""
    real_os = os

    def fake_fstat(fd):
        state = real_os.fstat(fd)
        mode = state.st_mode
        if stat.S_ISDIR(mode):
            mode &= ~0o022
        return SimpleNamespace(st_mode=mode, st_uid=0, st_size=state.st_size)

    shim = SimpleNamespace(
        O_RDONLY=real_os.O_RDONLY,
        O_DIRECTORY=real_os.O_DIRECTORY,
        O_NOFOLLOW=real_os.O_NOFOLLOW,
        O_NONBLOCK=real_os.O_NONBLOCK,
        O_CLOEXEC=real_os.O_CLOEXEC,
        open=real_os.open,
        fstat=fake_fstat,
        close=real_os.close,
        read=real_os.read,
    )
    monkeypatch.setattr(approval, "os", shim)


def _new_store(tmp_path, *, generation=900, roster_hash=ROSTER_HASH, active=True):
    tmp_path.mkdir(parents=True, exist_ok=True)
    path = tmp_path / "approval-rehearsal.sqlite"
    transaction.initialize_rehearsal_store(
        path, generation=generation, roster_sha256=roster_hash, roster_active=active
    )
    return path


def _snapshot(path):
    with sqlite3.connect(path) as connection:
        generation = connection.execute(
            "SELECT generation FROM approval_state WHERE scope = ?", (approval.SCOPE,)
        ).fetchone()[0]
        consumed = connection.execute(
            "SELECT COUNT(*) FROM consumed_receipts"
        ).fetchone()[0]
        grants = connection.execute("SELECT COUNT(*) FROM grants").fetchone()[0]
    return generation, consumed, grants


def test_isolated_enrollment_rehearsal_loads_two_synthetic_public_anchors(
    tmp_path, monkeypatch
):
    owner = Ed25519PrivateKey.generate()
    security = Ed25519PrivateKey.generate()
    owner_path = tmp_path / "etc" / "assistx" / "trust" / "runtime-approval-owner.pub"
    security_path = tmp_path / "etc" / "assistx" / "trust" / "runtime-approval-security.pub"
    _write_public_anchor(owner_path, owner)
    _write_public_anchor(security_path, security)
    monkeypatch.setattr(approval, "OWNER_TRUST_PATH", owner_path)
    monkeypatch.setattr(approval, "SECURITY_TRUST_PATH", security_path)
    _install_root_metadata_shim(monkeypatch)

    item = manifest()
    receipt = signed_receipt(item, owner, security)
    digest = approval.verify_rooted_dual_receipt(
        item, receipt, required_roster_sha256=ROSTER_HASH, now_ms=NOW_MS
    )
    assert digest == hashlib.sha256(
        json.dumps(receipt, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()
    loaded_owner, loaded_security = approval.load_dual_trust_anchors()
    assert approval._raw_key(loaded_owner) == approval._raw_key(owner.public_key())
    assert approval._raw_key(loaded_security) == approval._raw_key(security.public_key())
    assert {p.name for p in tmp_path.rglob("*") if p.is_file()} == {
        "runtime-approval-owner.pub", "runtime-approval-security.pub"
    }
    # Host filesystem ownership is still the invoking user; only fstat metadata
    # was shimmed. This test is not proof of real privileged enrollment.
    assert owner_path.stat().st_uid == os.getuid()
def test_transaction_consumes_nonce_cas_and_grant_atomically(tmp_path):
    path = _new_store(tmp_path)
    owner = Ed25519PrivateKey.generate()
    security = Ed25519PrivateKey.generate()
    item = manifest()
    receipt = signed_receipt(item, owner, security)

    result = transaction.apply_dual_approval_transaction(
        path, item, receipt, owner.public_key(), security.public_key(), now_ms=NOW_MS
    )
    assert result["generation"] == 901
    assert result["consumed_nonce"] == receipt["nonce"]
    assert len(result["receipt_sha256"]) == 64
    assert _snapshot(path) == (901, 1, 1)


def test_new_valid_receipt_cannot_reuse_consumed_nonce(tmp_path):
    path = _new_store(tmp_path)
    owner = Ed25519PrivateKey.generate()
    security = Ed25519PrivateKey.generate()
    first_manifest = manifest()
    first_receipt = signed_receipt(first_manifest, owner, security)
    transaction.apply_dual_approval_transaction(
        path, first_manifest, first_receipt, owner.public_key(), security.public_key(),
        now_ms=NOW_MS,
    )

    next_manifest = manifest(
        generation=902, expected=901, approval_id="approval-tranche3-02"
    )
    replayed_nonce_receipt = signed_receipt(
        next_manifest, owner, security, now_ms=NOW_MS + 1000, nonce=first_receipt["nonce"]
    )
    with pytest.raises(ValueError, match="replay_rejected"):
        transaction.apply_dual_approval_transaction(
            path, next_manifest, replayed_nonce_receipt, owner.public_key(),
            security.public_key(), now_ms=NOW_MS + 1000,
        )
    assert _snapshot(path) == (901, 1, 1)


def test_transaction_rejects_stale_generation_without_consuming_nonce(tmp_path):
    path = _new_store(tmp_path)
    owner = Ed25519PrivateKey.generate()
    security = Ed25519PrivateKey.generate()
    stale_manifest = manifest(generation=900, expected=899)
    receipt = signed_receipt(stale_manifest, owner, security)
    with pytest.raises(ValueError, match="generation_cas_failed"):
        transaction.apply_dual_approval_transaction(
            path, stale_manifest, receipt, owner.public_key(), security.public_key(),
            now_ms=NOW_MS,
        )
    assert _snapshot(path) == (900, 0, 0)
def test_transaction_rejects_roster_drift_and_revocation(tmp_path):
    owner = Ed25519PrivateKey.generate()
    security = Ed25519PrivateKey.generate()
    item = manifest()
    receipt = signed_receipt(item, owner, security)
    stale_roster_path = _new_store(
        tmp_path / "drift", roster_hash=hashlib.sha256(b"new-roster-epoch-2").hexdigest()
    )
    with pytest.raises(ValueError, match="roster_checksum_mismatch"):
        transaction.apply_dual_approval_transaction(
            stale_roster_path, item, receipt, owner.public_key(), security.public_key(),
            now_ms=NOW_MS,
        )
    assert _snapshot(stale_roster_path) == (900, 0, 0)

    revoked_path = _new_store(tmp_path / "revoked", active=False)
    with pytest.raises(ValueError, match="roster_inactive"):
        transaction.apply_dual_approval_transaction(
            revoked_path, item, receipt, owner.public_key(), security.public_key(),
            now_ms=NOW_MS,
        )
    assert _snapshot(revoked_path) == (900, 0, 0)


def test_transaction_rolls_back_nonce_and_generation_if_grant_insert_fails(tmp_path):
    path = _new_store(tmp_path)
    with sqlite3.connect(path) as connection:
        connection.execute(
            """
            CREATE TRIGGER injected_grant_failure BEFORE INSERT ON grants
            BEGIN SELECT RAISE(ABORT, 'injected grant write failure'); END
            """
        )
    owner = Ed25519PrivateKey.generate()
    security = Ed25519PrivateKey.generate()
    item = manifest()
    receipt = signed_receipt(item, owner, security)

    with pytest.raises(sqlite3.IntegrityError, match="injected grant write failure"):
        transaction.apply_dual_approval_transaction(
            path, item, receipt, owner.public_key(), security.public_key(), now_ms=NOW_MS
        )
    assert _snapshot(path) == (900, 0, 0)


def test_concurrent_same_generation_approvals_only_one_commits(tmp_path):
    path = _new_store(tmp_path)
    owner = Ed25519PrivateKey.generate()
    security = Ed25519PrivateKey.generate()
    item = manifest()
    receipt = signed_receipt(item, owner, security)

    def attempt():
        try:
            return transaction.apply_dual_approval_transaction(
                path, item, receipt, owner.public_key(), security.public_key(),
                now_ms=NOW_MS,
            )
        except ValueError as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: attempt(), range(2)))
    assert sum(isinstance(result, dict) for result in results) == 1
    assert sum(result == "dual_gate_generation_cas_failed" for result in results) == 1
    assert _snapshot(path) == (901, 1, 1)
