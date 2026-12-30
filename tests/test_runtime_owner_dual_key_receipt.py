from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import runtime_owner_dual_key_receipt as approval  # noqa: E402, I001


ROSTER_HASH = hashlib.sha256(b"independent-required-node-roster").hexdigest()


def manifest():
    payload = {
        "approved_by": "owner@example.invalid",
        "approval_id": "approval-cycle229-test-01",
        "generation": 901,
        "expected_current_generation": 900,
    }
    return SimpleNamespace(
        payload=payload,
        checksum=hashlib.sha256(b"exact canonical manifest fixture").hexdigest(),
    )


def sign(private_key, message):
    return base64.urlsafe_b64encode(private_key.sign(message)).decode("ascii").rstrip("=")


def signed_receipt(item, owner_private, security_private, now):
    receipt = {
        "schema_version": approval.SCHEMA,
        "scope": approval.SCOPE,
        "signature_algorithm": "Ed25519",
        "owner_signature_key_id": approval.OWNER_KEY_ID,
        "security_signature_key_id": approval.SECURITY_KEY_ID,
        "approved_by": item.payload["approved_by"],
        "witnessed_by": "independent-security@example.invalid",
        "approval_id": item.payload["approval_id"],
        "manifest_checksum": item.checksum,
        "required_roster_sha256": ROSTER_HASH,
        "generation": item.payload["generation"],
        "expected_current_generation": item.payload["expected_current_generation"],
        "issued_at_ms": now - 1000,
        "expires_at_ms": now + 120_000,
        "nonce": "a" * 32,
    }
    message = approval.signing_message(receipt)
    receipt["owner_signature"] = sign(owner_private, message)
    receipt["security_signature"] = sign(security_private, message)
    return receipt


def verify(item, receipt, owner_private, security_private, now):
    return approval.verify_dual_receipt(
        item,
        receipt,
        owner_private.public_key(),
        security_private.public_key(),
        required_roster_sha256=ROSTER_HASH,
        now_ms=now,
    )


def test_both_distinct_ed25519_signatures_verify_same_exact_grant():
    item = manifest()
    owner = Ed25519PrivateKey.generate()
    security = Ed25519PrivateKey.generate()
    now = 1_800_000_000_000
    receipt = signed_receipt(item, owner, security, now)
    digest = verify(item, receipt, owner, security, now)
    assert len(digest) == 64
    assert digest == hashlib.sha256(
        json.dumps(receipt, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()


def test_missing_signature_or_v1_single_signature_receipt_is_rejected():
    item = manifest()
    owner = Ed25519PrivateKey.generate()
    security = Ed25519PrivateKey.generate()
    now = 1_800_000_000_000
    receipt = signed_receipt(item, owner, security, now)
    del receipt["security_signature"]
    with pytest.raises(ValueError, match="fields_invalid"):
        verify(item, receipt, owner, security, now)

    legacy = {"schema_version": "assistx.canonical-runtime-owner-approval.v1",
              "signature": "A" * 86}
    with pytest.raises(ValueError, match="fields_invalid"):
        verify(item, legacy, owner, security, now)


@pytest.mark.parametrize("role", ["owner", "security"])
def test_wrong_key_for_either_role_is_rejected(role):
    item = manifest()
    owner = Ed25519PrivateKey.generate()
    security = Ed25519PrivateKey.generate()
    now = 1_800_000_000_000
    receipt = signed_receipt(item, owner, security, now)
    if role == "owner":
        with pytest.raises(ValueError, match="owner_signature_invalid"):
            approval.verify_dual_receipt(
                item, receipt, Ed25519PrivateKey.generate().public_key(),
                security.public_key(), required_roster_sha256=ROSTER_HASH, now_ms=now
            )
    else:
        with pytest.raises(ValueError, match="security_signature_invalid"):
            approval.verify_dual_receipt(
                item, receipt, owner.public_key(),
                Ed25519PrivateKey.generate().public_key(),
                required_roster_sha256=ROSTER_HASH, now_ms=now
            )


def test_same_key_cannot_fill_both_authority_roles():
    item = manifest()
    owner = Ed25519PrivateKey.generate()
    now = 1_800_000_000_000
    receipt = signed_receipt(item, owner, Ed25519PrivateKey.generate(), now)
    with pytest.raises(ValueError, match="anchors_must_be_distinct"):
        approval.verify_dual_receipt(
            item, receipt, owner.public_key(), owner.public_key(),
            required_roster_sha256=ROSTER_HASH, now_ms=now
        )


def test_swapped_signatures_do_not_cross_authorize_roles():
    item = manifest()
    owner = Ed25519PrivateKey.generate()
    security = Ed25519PrivateKey.generate()
    now = 1_800_000_000_000
    receipt = signed_receipt(item, owner, security, now)
    receipt["owner_signature"], receipt["security_signature"] = (
        receipt["security_signature"], receipt["owner_signature"]
    )
    with pytest.raises(ValueError, match="owner_signature_invalid"):
        verify(item, receipt, owner, security, now)


def test_witness_must_be_a_distinct_named_identity():
    item = manifest()
    owner = Ed25519PrivateKey.generate()
    security = Ed25519PrivateKey.generate()
    now = 1_800_000_000_000
    receipt = signed_receipt(item, owner, security, now)
    receipt["witnessed_by"] = receipt["approved_by"].upper()
    receipt["owner_signature"] = sign(owner, approval.signing_message(receipt))
    receipt["security_signature"] = sign(security, approval.signing_message(receipt))
    with pytest.raises(ValueError, match="signer_identities_must_differ"):
        verify(item, receipt, owner, security, now)


def test_key_ids_scope_and_schema_are_fixed():
    item = manifest()
    owner = Ed25519PrivateKey.generate()
    security = Ed25519PrivateKey.generate()
    now = 1_800_000_000_000
    for field, value in (
        ("owner_signature_key_id", "runtime-projection-v1"),
        ("security_signature_key_id", "executor-v1"),
        ("scope", "other-purpose"),
        ("schema_version", "assistx.canonical-runtime-owner-approval.v1"),
    ):
        receipt = signed_receipt(item, owner, security, now)
        receipt[field] = value
        with pytest.raises(ValueError, match="domain_invalid"):
            verify(item, receipt, owner, security, now)


def test_manifest_roster_generation_and_owner_identity_are_bound():
    item = manifest()
    owner = Ed25519PrivateKey.generate()
    security = Ed25519PrivateKey.generate()
    now = 1_800_000_000_000
    receipt = signed_receipt(item, owner, security, now)
    receipt["manifest_checksum"] = "0" * 64
    with pytest.raises(ValueError, match="manifest_mismatch"):
        verify(item, receipt, owner, security, now)

    receipt = signed_receipt(item, owner, security, now)
    with pytest.raises(ValueError, match="roster_checksum_mismatch"):
        approval.verify_dual_receipt(
            item, receipt, owner.public_key(), security.public_key(),
            required_roster_sha256="f" * 64, now_ms=now
        )

    receipt = signed_receipt(item, owner, security, now)
    receipt["generation"] += 1
    with pytest.raises(ValueError, match="generation_mismatch"):
        verify(item, receipt, owner, security, now)

    receipt = signed_receipt(item, owner, security, now)
    receipt["approved_by"] = "different-owner"
    with pytest.raises(ValueError, match="identity_mismatch"):
        verify(item, receipt, owner, security, now)


def test_security_signature_binds_witness_identity_and_all_unsigned_claims():
    item = manifest()
    owner = Ed25519PrivateKey.generate()
    security = Ed25519PrivateKey.generate()
    now = 1_800_000_000_000
    receipt = signed_receipt(item, owner, security, now)
    receipt["witnessed_by"] = "replacement-witness"
    receipt["owner_signature"] = sign(owner, approval.signing_message(receipt))
    with pytest.raises(ValueError, match="security_signature_invalid"):
        verify(item, receipt, owner, security, now)


@pytest.mark.parametrize(
    "issued_offset, lifetime",
    [(-900_000, 1000), (50_000, 100_000), (-1000, 301_000), (-1000, 0)],
)
def test_stale_future_or_excess_lifetime_receipt_is_rejected(issued_offset, lifetime):
    item = manifest()
    owner = Ed25519PrivateKey.generate()
    security = Ed25519PrivateKey.generate()
    now = 1_800_000_000_000
    receipt = signed_receipt(item, owner, security, now)
    receipt["issued_at_ms"] = now + issued_offset
    receipt["expires_at_ms"] = receipt["issued_at_ms"] + lifetime
    message = approval.signing_message(receipt)
    receipt["owner_signature"] = sign(owner, message)
    receipt["security_signature"] = sign(security, message)
    with pytest.raises(ValueError, match="receipt_stale"):
        verify(item, receipt, owner, security, now)


def test_bool_integer_nonce_and_noncanonical_signature_are_rejected():
    item = manifest()
    owner = Ed25519PrivateKey.generate()
    security = Ed25519PrivateKey.generate()
    now = 1_800_000_000_000
    receipt = signed_receipt(item, owner, security, now)
    receipt["generation"] = True
    with pytest.raises(ValueError, match="integer_claim_invalid"):
        verify(item, receipt, owner, security, now)

    receipt = signed_receipt(item, owner, security, now)
    receipt["nonce"] = "Z" * 32
    with pytest.raises(ValueError, match="nonce_invalid"):
        verify(item, receipt, owner, security, now)

    receipt = signed_receipt(item, owner, security, now)
    receipt["owner_signature"] = receipt["owner_signature"] + "="
    with pytest.raises(ValueError, match="owner_signature_malformed"):
        verify(item, receipt, owner, security, now)


def test_receipt_reader_rejects_duplicate_json_properties(tmp_path):
    path = tmp_path / "duplicate.json"
    path.write_text('{"schema_version":"one","schema_version":"two"}')
    with pytest.raises(ValueError, match="duplicate_dual_owner_approval_field"):
        approval.read_receipt(path)


def test_receipt_reader_rejects_symlink_and_oversized_file(tmp_path):
    source = tmp_path / "source.json"
    source.write_text("{}")
    link = tmp_path / "receipt-link.json"
    link.symlink_to(source)
    with pytest.raises(OSError):
        approval.read_receipt(link)

    source.write_bytes(b"x" * (approval.MAX_RECEIPT + 1))
    with pytest.raises(ValueError, match="size_invalid"):
        approval.read_receipt(source)


def test_fixed_anchor_loader_has_no_path_override_and_fails_closed(tmp_path, monkeypatch):
    assert not __import__("inspect").signature(approval.load_dual_trust_anchors).parameters
    missing = tmp_path / "missing" / "owner.pub"
    monkeypatch.setattr(approval, "OWNER_TRUST_PATH", missing)
    monkeypatch.setattr(approval, "SECURITY_TRUST_PATH", tmp_path / "missing" / "security.pub")
    with pytest.raises(ValueError, match="trust_anchor_missing|trust_path_untrusted"):
        approval.load_dual_trust_anchors()


@pytest.mark.skipif(os.geteuid() == 0, reason="unprivileged owner-path rejection test")
def test_user_owned_candidate_cannot_become_a_trust_anchor(tmp_path, monkeypatch):
    candidate = tmp_path / "runtime-approval-owner.pub"
    candidate.write_text("-----BEGIN PUBLIC KEY-----\nnot-a-key\n-----END PUBLIC KEY-----\n")
    candidate.chmod(0o600)
    monkeypatch.setattr(approval, "OWNER_TRUST_PATH", candidate)
    with pytest.raises(ValueError, match="trust_path_untrusted"):
        approval._load_root_owned_ed25519(candidate)


def test_whitespace_only_witness_identity_is_rejected():
    item = manifest()
    owner = Ed25519PrivateKey.generate()
    security = Ed25519PrivateKey.generate()
    now = 1_800_000_000_000
    receipt = signed_receipt(item, owner, security, now)
    receipt["witnessed_by"] = "   "
    with pytest.raises(ValueError, match="identity_invalid"):
        verify(item, receipt, owner, security, now)


def test_rooted_entrypoint_fails_closed_without_fixed_trust_anchors(tmp_path, monkeypatch):
    item = manifest()
    owner = Ed25519PrivateKey.generate()
    security = Ed25519PrivateKey.generate()
    now = 1_800_000_000_000
    receipt = signed_receipt(item, owner, security, now)
    missing = tmp_path / "trust" / "owner.pub"
    monkeypatch.setattr(approval, "OWNER_TRUST_PATH", missing)
    monkeypatch.setattr(approval, "SECURITY_TRUST_PATH", tmp_path / "trust" / "security.pub")
    with pytest.raises(ValueError, match="trust_anchor_missing|trust_path_untrusted"):
        approval.verify_rooted_dual_receipt(
            item, receipt, required_roster_sha256=ROSTER_HASH, now_ms=now
        )


def test_v1_domain_signature_cannot_be_replayed_into_dual_v1():
    item = manifest()
    owner = Ed25519PrivateKey.generate()
    security = Ed25519PrivateKey.generate()
    now = 1_800_000_000_000
    receipt = signed_receipt(item, owner, security, now)
    unsigned = {
        key: value for key, value in receipt.items()
        if key not in approval.SIGNATURE_FIELDS
    }
    legacy_message = (
        b"auto-assist:canonical-runtime-owner-approval:v1\n"
        + json.dumps(
            unsigned, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
    )
    receipt["owner_signature"] = sign(owner, legacy_message)
    receipt["security_signature"] = sign(security, legacy_message)
    with pytest.raises(ValueError, match="owner_signature_invalid"):
        verify(item, receipt, owner, security, now)


def test_unknown_receipt_fields_are_rejected_before_signature_check():
    item = manifest()
    owner = Ed25519PrivateKey.generate()
    security = Ed25519PrivateKey.generate()
    now = 1_800_000_000_000
    receipt = signed_receipt(item, owner, security, now)
    receipt["production_admission"] = True
    with pytest.raises(ValueError, match="fields_invalid"):
        verify(item, receipt, owner, security, now)


def test_nonfinite_json_values_are_rejected(tmp_path):
    path = tmp_path / "nonfinite.json"
    path.write_text('{"issued_at_ms":NaN}')
    with pytest.raises(ValueError, match="nonfinite_json"):
        approval.read_receipt(path)


def test_receipt_reader_completes_short_reads(tmp_path, monkeypatch):
    path = tmp_path / "short-read.json"
    path.write_bytes(b'{"receipt":"complete"}')
    real_read = approval.os.read

    def short_read(fd, size):
        return real_read(fd, min(size, 3))

    monkeypatch.setattr(approval.os, "read", short_read)
    assert approval.read_receipt(path) == {"receipt": "complete"}


def test_receipt_reader_rejects_directory_and_fifo(tmp_path):
    directory = tmp_path / "receipt-directory"
    directory.mkdir()
    with pytest.raises(ValueError, match="not_regular"):
        approval.read_receipt(directory)

    fifo = tmp_path / "receipt.fifo"
    os.mkfifo(fifo)
    with pytest.raises(ValueError, match="not_regular"):
        approval.read_receipt(fifo)


def test_receipt_reader_rejects_invalid_utf8_and_non_object(tmp_path):
    invalid_utf8 = tmp_path / "invalid-utf8.json"
    invalid_utf8.write_bytes(b"{\xff}")
    with pytest.raises(ValueError, match="json_invalid"):
        approval.read_receipt(invalid_utf8)

    array = tmp_path / "array.json"
    array.write_text("[]")
    with pytest.raises(ValueError, match="not_object"):
        approval.read_receipt(array)


def _root_metadata_test_os(monkeypatch, *, unsafe_directory=None):
    import stat

    real_os = os
    real_fstat = real_os.fstat

    def fake_fstat(fd):
        state = real_fstat(fd)
        mode = state.st_mode
        if stat.S_ISDIR(mode):
            opened_path = Path(real_os.readlink(f"/proc/self/fd/{fd}"))
            if unsafe_directory is not None and opened_path == unsafe_directory:
                mode |= 0o022
            else:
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


def _write_public_anchor(path, private_key, mode=0o644):
    from cryptography.hazmat.primitives import serialization

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(
        private_key.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    )
    path.chmod(mode)


def test_openat_loader_reads_two_distinct_fixed_ed25519_anchors(tmp_path, monkeypatch):
    owner = Ed25519PrivateKey.generate()
    security = Ed25519PrivateKey.generate()
    owner_path = tmp_path / "etc" / "assistx" / "trust" / "owner.pub"
    security_path = tmp_path / "etc" / "assistx" / "trust" / "security.pub"
    _write_public_anchor(owner_path, owner)
    _write_public_anchor(security_path, security)
    monkeypatch.setattr(approval, "OWNER_TRUST_PATH", owner_path)
    monkeypatch.setattr(approval, "SECURITY_TRUST_PATH", security_path)
    _root_metadata_test_os(monkeypatch)

    loaded_owner, loaded_security = approval.load_dual_trust_anchors()
    assert approval._raw_key(loaded_owner) == approval._raw_key(owner.public_key())
    assert approval._raw_key(loaded_security) == approval._raw_key(security.public_key())
    assert approval._raw_key(loaded_owner) != approval._raw_key(loaded_security)


def test_openat_loader_rejects_same_public_key_for_both_roles(tmp_path, monkeypatch):
    shared = Ed25519PrivateKey.generate()
    owner_path = tmp_path / "trust" / "owner.pub"
    security_path = tmp_path / "trust" / "security.pub"
    _write_public_anchor(owner_path, shared)
    _write_public_anchor(security_path, shared)
    monkeypatch.setattr(approval, "OWNER_TRUST_PATH", owner_path)
    monkeypatch.setattr(approval, "SECURITY_TRUST_PATH", security_path)
    _root_metadata_test_os(monkeypatch)

    with pytest.raises(ValueError, match="anchors_must_be_distinct"):
        approval.load_dual_trust_anchors()


def test_openat_loader_rejects_group_world_writable_anchor(tmp_path, monkeypatch):
    owner = Ed25519PrivateKey.generate()
    path = tmp_path / "trust" / "owner.pub"
    _write_public_anchor(path, owner, mode=0o666)
    _root_metadata_test_os(monkeypatch)

    with pytest.raises(ValueError, match="anchor_untrusted"):
        approval._load_root_owned_ed25519(path)


def test_openat_loader_rejects_group_world_writable_parent(tmp_path, monkeypatch):
    owner = Ed25519PrivateKey.generate()
    unsafe = tmp_path / "unsafe"
    path = unsafe / "owner.pub"
    _write_public_anchor(path, owner)
    unsafe.chmod(0o777)
    _root_metadata_test_os(monkeypatch, unsafe_directory=unsafe)

    with pytest.raises(ValueError, match="path_untrusted"):
        approval._load_root_owned_ed25519(path)


def test_openat_loader_rejects_symlinked_parent_and_leaf(tmp_path, monkeypatch):
    owner = Ed25519PrivateKey.generate()
    actual = tmp_path / "actual"
    target = actual / "owner.pub"
    _write_public_anchor(target, owner)
    parent_link = tmp_path / "parent-link"
    parent_link.symlink_to(actual, target_is_directory=True)
    _root_metadata_test_os(monkeypatch)

    with pytest.raises(ValueError, match="path_untrusted"):
        approval._load_root_owned_ed25519(parent_link / "owner.pub")

    leaf_link = tmp_path / "leaf-link.pub"
    leaf_link.symlink_to(target)
    with pytest.raises(ValueError, match="anchor_untrusted"):
        approval._load_root_owned_ed25519(leaf_link)


def test_openat_loader_rejects_non_ed25519_public_key(tmp_path, monkeypatch):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    private = ec.generate_private_key(ec.SECP256R1())
    path = tmp_path / "trust" / "owner.pub"
    path.parent.mkdir(parents=True)
    path.write_bytes(
        private.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    )
    path.chmod(0o644)
    _root_metadata_test_os(monkeypatch)

    with pytest.raises(ValueError, match="must_be_ed25519"):
        approval._load_root_owned_ed25519(path)


def test_dual_verifier_is_stateless_and_does_not_consume_nonce():
    item = manifest()
    owner = Ed25519PrivateKey.generate()
    security = Ed25519PrivateKey.generate()
    now = 1_800_000_000_000
    receipt = signed_receipt(item, owner, security, now)

    first = verify(item, receipt, owner, security, now)
    second = verify(item, receipt, owner, security, now)
    assert first == second
    # This is an explicit integration limitation, not replay protection.
    # The production caller must atomically consume nonce/hash and CAS the
    # generation in the same durable transaction as its state transition.


def test_nonce_is_covered_by_both_signatures():
    item = manifest()
    owner = Ed25519PrivateKey.generate()
    security = Ed25519PrivateKey.generate()
    now = 1_800_000_000_000
    receipt = signed_receipt(item, owner, security, now)
    receipt["nonce"] = "b" * 32
    with pytest.raises(ValueError, match="owner_signature_invalid"):
        verify(item, receipt, owner, security, now)


def test_receipt_reader_rejects_symlinked_parent_directory(tmp_path):
    target_dir = tmp_path / "real-receipts"
    target_dir.mkdir()
    target = target_dir / "receipt.json"
    target.write_text('{"receipt":"valid-json"}')
    parent_link = tmp_path / "receipt-parent-link"
    parent_link.symlink_to(target_dir, target_is_directory=True)

    with pytest.raises(OSError):
        approval.read_receipt(parent_link / "receipt.json")


def test_receipt_reader_rejects_parent_traversal_path(tmp_path):
    path = tmp_path / "receipt.json"
    path.write_text('{"receipt":"valid-json"}')

    with pytest.raises(ValueError, match="path_untrusted"):
        approval.read_receipt(tmp_path / "child" / ".." / "receipt.json")


@pytest.mark.parametrize(
    "bad_manifest",
    [
        None,
        SimpleNamespace(payload=None, checksum="0" * 64),
        SimpleNamespace(payload={"approved_by": "owner"}, checksum="0" * 64),
        SimpleNamespace(
            payload={
                "approved_by": "owner",
                "approval_id": "approval",
                "generation": True,
                "expected_current_generation": 0,
            },
            checksum="0" * 64,
        ),
        SimpleNamespace(
            payload={
                "approved_by": "owner",
                "approval_id": "approval",
                "generation": 3,
                "expected_current_generation": 1,
            },
            checksum="0" * 64,
        ),
        SimpleNamespace(
            payload={
                "approved_by": "owner",
                "approval_id": "approval",
                "generation": 2,
                "expected_current_generation": 1,
            },
            checksum="not-a-checksum",
        ),
    ],
)
def test_malformed_manifest_fails_closed_with_value_error(bad_manifest):
    valid_manifest = manifest()
    owner = Ed25519PrivateKey.generate()
    security = Ed25519PrivateKey.generate()
    now = 1_800_000_000_000
    receipt = signed_receipt(valid_manifest, owner, security, now)
    with pytest.raises(ValueError, match="manifest_invalid"):
        approval.verify_dual_receipt(
            bad_manifest,
            receipt,
            owner.public_key(),
            security.public_key(),
            required_roster_sha256=ROSTER_HASH,
            now_ms=now,
        )


def test_openat_loader_closes_new_directory_fd_when_fstat_raises(tmp_path, monkeypatch):
    import stat

    real_os = os
    opened = []
    calls = 0

    def tracked_open(*args, **kwargs):
        fd = real_os.open(*args, **kwargs)
        opened.append(fd)
        return fd

    def failing_fstat(fd):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("injected fstat failure")
        state = real_os.fstat(fd)
        mode = state.st_mode & ~0o022 if stat.S_ISDIR(state.st_mode) else state.st_mode
        return SimpleNamespace(st_mode=mode, st_uid=0, st_size=state.st_size)

    shim = SimpleNamespace(
        O_RDONLY=real_os.O_RDONLY,
        O_DIRECTORY=real_os.O_DIRECTORY,
        O_NOFOLLOW=real_os.O_NOFOLLOW,
        O_NONBLOCK=real_os.O_NONBLOCK,
        O_CLOEXEC=real_os.O_CLOEXEC,
        open=tracked_open,
        fstat=failing_fstat,
        close=real_os.close,
        read=real_os.read,
    )
    monkeypatch.setattr(approval, "os", shim)
    path = tmp_path / "trust" / "owner.pub"

    with pytest.raises(OSError, match="injected fstat failure"):
        approval._load_root_owned_ed25519(path)
    assert len(opened) == 2
    for fd in opened:
        with pytest.raises(OSError):
            real_os.fstat(fd)


@pytest.mark.parametrize(
    "generation, expected",
    [(-1, -2), (0, -1), (2**63, 2**63 - 1)],
)
def test_manifest_generation_range_and_monotonicity_are_enforced(generation, expected):
    item = manifest()
    item.payload["generation"] = generation
    item.payload["expected_current_generation"] = expected
    owner = Ed25519PrivateKey.generate()
    security = Ed25519PrivateKey.generate()
    now = 1_800_000_000_000
    receipt = signed_receipt(manifest(), owner, security, now)
    with pytest.raises(ValueError, match="manifest_invalid"):
        verify(item, receipt, owner, security, now)


@pytest.mark.parametrize("untrusted_kind", ["directory", "leaf"])
def test_openat_loader_rejects_non_root_owned_anchor_components(tmp_path, monkeypatch, untrusted_kind):
    import stat

    owner = Ed25519PrivateKey.generate()
    parent = tmp_path / "trust"
    path = parent / "owner.pub"
    _write_public_anchor(path, owner)
    real_os = os
    real_fstat = real_os.fstat

    def fake_fstat(fd):
        state = real_fstat(fd)
        opened_path = Path(real_os.readlink(f"/proc/self/fd/{fd}"))
        mode = state.st_mode
        if stat.S_ISDIR(mode):
            mode &= ~0o022
        untrusted = (
            (untrusted_kind == "directory" and opened_path == parent)
            or (untrusted_kind == "leaf" and opened_path == path)
        )
        return SimpleNamespace(st_mode=mode, st_uid=1000 if untrusted else 0, st_size=state.st_size)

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

    expected = "path_untrusted" if untrusted_kind == "directory" else "anchor_untrusted"
    with pytest.raises(ValueError, match=expected):
        approval._load_root_owned_ed25519(path)
