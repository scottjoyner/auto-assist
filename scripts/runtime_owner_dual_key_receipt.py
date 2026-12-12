"""Isolated dual-signature owner approval verifier.

This module is a review candidate only. It is not imported by the production
publisher and does not enroll keys, grant runtime admission, or write a graph.
Both Ed25519 trust anchors must be provisioned independently by an administrator.
"""
from __future__ import annotations

import base64
import binascii
import errno
import hashlib
import json
import os
import re
import stat
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

OWNER_TRUST_PATH = Path("/etc/assistx/trust/runtime-approval-owner.pub")
SECURITY_TRUST_PATH = Path("/etc/assistx/trust/runtime-approval-security.pub")
SCHEMA = "assistx.canonical-runtime-owner-approval.dual.v1"
SCOPE = "auto-assist:canonical-runtime-grant"
OWNER_KEY_ID = "assistx-runtime-approval-owner-v2"
SECURITY_KEY_ID = "assistx-runtime-approval-security-v1"
DOMAIN = b"auto-assist:canonical-runtime-owner-approval:dual:v1\n"
MAX_RECEIPT = 8192
MAX_LIFETIME_MS = 300_000
SIGNATURE_FIELDS = frozenset({"owner_signature", "security_signature"})
FIELDS = frozenset(
    {
        "schema_version",
        "scope",
        "signature_algorithm",
        "owner_signature_key_id",
        "security_signature_key_id",
        "approved_by",
        "witnessed_by",
        "approval_id",
        "manifest_checksum",
        "required_roster_sha256",
        "generation",
        "expected_current_generation",
        "issued_at_ms",
        "expires_at_ms",
        "nonce",
        "owner_signature",
        "security_signature",
    }
)


def _canonical(value: dict[str, Any]) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def signing_message(receipt: dict[str, Any]) -> bytes:
    """Return the exact domain-separated bytes both signers must approve."""
    unsigned = {key: value for key, value in receipt.items() if key not in SIGNATURE_FIELDS}
    return DOMAIN + _canonical(unsigned)


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_dual_owner_approval_field")
        result[key] = value
    return result


def _read_bounded(fd: int, maximum: int, error_code: str) -> bytes:
    """Read to EOF despite short reads, while never buffering more than max+1."""
    chunks = bytearray()
    while len(chunks) <= maximum:
        block = os.read(fd, min(4096, maximum + 1 - len(chunks)))
        if not block:
            break
        chunks.extend(block)
    if not chunks or len(chunks) > maximum:
        raise ValueError(error_code)
    return bytes(chunks)


def _open_nofollow_file(path: Path) -> int:
    """Open an absolute path without following any parent or leaf symlink."""
    if not path.is_absolute() or any(part in (".", "..") for part in path.parts):
        raise ValueError("dual_owner_receipt_path_untrusted")
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    directory_fd = os.open("/", directory_flags)
    try:
        for component in path.parts[1:-1]:
            next_fd = os.open(component, directory_flags, dir_fd=directory_fd)
            previous_fd = directory_fd
            directory_fd = next_fd
            os.close(previous_fd)
        return os.open(
            path.name,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
            dir_fd=directory_fd,
        )
    finally:
        os.close(directory_fd)


def read_receipt(path: Path) -> dict[str, Any]:
    """Read a bounded detached receipt, refusing symlink paths and special files."""
    fd = _open_nofollow_file(path)
    try:
        state = os.fstat(fd)
        if not stat.S_ISREG(state.st_mode):
            raise ValueError("dual_owner_receipt_not_regular")
        if not 1 <= state.st_size <= MAX_RECEIPT:
            raise ValueError("dual_owner_receipt_size_invalid")
        raw = _read_bounded(fd, MAX_RECEIPT, "dual_owner_receipt_size_invalid")
    finally:
        os.close(fd)
    try:
        result = json.loads(
            raw,
            object_pairs_hook=_unique_pairs,
            parse_constant=lambda _: (_ for _ in ()).throw(
                ValueError("dual_owner_nonfinite_json")
            ),
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("dual_owner_receipt_json_invalid") from exc
    if not isinstance(result, dict):
        raise ValueError("dual_owner_receipt_not_object")
    return result


def _load_root_owned_ed25519(path: Path) -> Ed25519PublicKey:
    """Load a fixed trust anchor through no-follow directory FDs.

    Every opened directory and the leaf must be root-owned and not
    group/world-writable. Walking with dir_fd + O_NOFOLLOW avoids the
    lstat-then-open parent-directory substitution race.
    """
    if not path.is_absolute() or any(part in (".", "..") for part in path.parts):
        raise ValueError("dual_key_trust_path_untrusted")
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    directory_fd = os.open("/", directory_flags)
    anchor_fd = None
    try:
        root_state = os.fstat(directory_fd)
        if (
            not stat.S_ISDIR(root_state.st_mode)
            or root_state.st_uid != 0
            or root_state.st_mode & 0o022
        ):
            raise ValueError("dual_key_trust_path_untrusted")

        for component in path.parts[1:-1]:
            try:
                next_fd = os.open(component, directory_flags, dir_fd=directory_fd)
            except FileNotFoundError as exc:
                raise ValueError("dual_key_trust_anchor_missing") from exc
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise ValueError("dual_key_trust_path_untrusted") from exc
                raise
            try:
                state = os.fstat(next_fd)
                if (
                    not stat.S_ISDIR(state.st_mode)
                    or state.st_uid != 0
                    or state.st_mode & 0o022
                ):
                    raise ValueError("dual_key_trust_path_untrusted")
            except BaseException:
                os.close(next_fd)
                raise
            previous_fd = directory_fd
            directory_fd = next_fd
            os.close(previous_fd)

        try:
            anchor_fd = os.open(
                path.name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                dir_fd=directory_fd,
            )
        except FileNotFoundError as exc:
            raise ValueError("dual_key_trust_anchor_missing") from exc
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                raise ValueError("dual_key_trust_anchor_untrusted") from exc
            raise
    finally:
        os.close(directory_fd)

    try:
        state = os.fstat(anchor_fd)
        if (
            state.st_uid != 0
            or not stat.S_ISREG(state.st_mode)
            or state.st_mode & 0o022
        ):
            raise ValueError("dual_key_trust_anchor_untrusted")
        if not 40 <= state.st_size <= 4096:
            raise ValueError("dual_key_trust_anchor_invalid")
        raw = _read_bounded(anchor_fd, 4096, "dual_key_trust_anchor_invalid")
    finally:
        os.close(anchor_fd)
    try:
        key = serialization.load_pem_public_key(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("dual_key_trust_anchor_invalid") from exc
    if not isinstance(key, Ed25519PublicKey):
        raise ValueError("dual_key_trust_anchor_must_be_ed25519")
    return key


def _raw_key(key: Ed25519PublicKey) -> bytes:
    if not isinstance(key, Ed25519PublicKey):
        raise ValueError("dual_key_anchor_must_be_ed25519")
    return key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def load_dual_trust_anchors() -> tuple[Ed25519PublicKey, Ed25519PublicKey]:
    """Load both administrator-provisioned anchors from fixed, non-overridable paths."""
    owner_key = _load_root_owned_ed25519(OWNER_TRUST_PATH)
    security_key = _load_root_owned_ed25519(SECURITY_TRUST_PATH)
    if _raw_key(owner_key) == _raw_key(security_key):
        raise ValueError("dual_key_anchors_must_be_distinct")
    return owner_key, security_key


def _decode_signature(value: Any, field: str) -> bytes:
    if type(value) is not str or not re.fullmatch(r"[A-Za-z0-9_-]{86}", value):
        raise ValueError(f"dual_owner_{field}_malformed")
    try:
        decoded = base64.b64decode(value + "==", altchars=b"-_", validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"dual_owner_{field}_malformed") from exc
    if (
        len(decoded) != 64
        or base64.urlsafe_b64encode(decoded).decode("ascii").rstrip("=") != value
    ):
        raise ValueError(f"dual_owner_{field}_malformed")
    return decoded


def _identity(receipt: dict[str, Any], field: str) -> str:
    value = receipt[field]
    if (
        type(value) is not str
        or not 1 <= len(value) <= 128
        or not value.strip()
        or value.strip().casefold() in {"unknown", "unresolved", "replace-me", "none", "null"}
    ):
        raise ValueError("dual_owner_identity_invalid")
    return value.strip()


def verify_dual_receipt(
    manifest: Any,
    receipt: dict[str, Any],
    owner_key: Ed25519PublicKey,
    security_key: Ed25519PublicKey,
    *,
    required_roster_sha256: str,
    now_ms: int,
) -> str:
    """Require two distinct Ed25519 authorities over the same exact grant.

    This verifies authorization evidence only. It does not attest runtime
    health, open a database, mutate a graph, or admit a task/model. The nonce
    is authenticated but not consumed here: this stateless verifier accepts
    the same still-valid receipt more than once. A caller must atomically
    enforce a durable one-time nonce/receipt-hash fence and generation CAS in
    the same transaction as the authorized state transition.
    """
    if not isinstance(receipt, dict) or set(receipt) != FIELDS:
        raise ValueError("dual_owner_receipt_fields_invalid")
    try:
        manifest_payload = manifest.payload
        manifest_checksum = manifest.checksum
    except (AttributeError, TypeError) as exc:
        raise ValueError("dual_owner_manifest_invalid") from exc
    if not isinstance(manifest_payload, dict):
        raise ValueError("dual_owner_manifest_invalid")
    required_manifest_fields = {
        "approved_by", "approval_id", "generation", "expected_current_generation"
    }
    if not required_manifest_fields.issubset(manifest_payload):
        raise ValueError("dual_owner_manifest_invalid")
    for field in ("approved_by", "approval_id"):
        value = manifest_payload[field]
        if (
            type(value) is not str
            or not 1 <= len(value) <= 128
            or not value.strip()
            or value.strip().casefold() in {"unknown", "unresolved", "replace-me", "none", "null"}
        ):
            raise ValueError("dual_owner_manifest_invalid")
    expected_generation = manifest_payload["expected_current_generation"]
    generation = manifest_payload["generation"]
    if (
        type(expected_generation) is not int
        or type(generation) is not int
        or expected_generation < 0
        or generation != expected_generation + 1
        or generation >= 2**63
    ):
        raise ValueError("dual_owner_manifest_invalid")
    if type(manifest_checksum) is not str or not re.fullmatch(r"[0-9a-f]{64}", manifest_checksum):
        raise ValueError("dual_owner_manifest_invalid")
    if _raw_key(owner_key) == _raw_key(security_key):
        raise ValueError("dual_key_anchors_must_be_distinct")
    if (
        receipt["schema_version"] != SCHEMA
        or receipt["scope"] != SCOPE
        or receipt["signature_algorithm"] != "Ed25519"
        or receipt["owner_signature_key_id"] != OWNER_KEY_ID
        or receipt["security_signature_key_id"] != SECURITY_KEY_ID
    ):
        raise ValueError("dual_owner_receipt_domain_invalid")

    approved_by = _identity(receipt, "approved_by")
    witnessed_by = _identity(receipt, "witnessed_by")
    if approved_by.casefold() == witnessed_by.casefold():
        raise ValueError("dual_owner_signer_identities_must_differ")
    if approved_by != manifest_payload["approved_by"]:
        raise ValueError("dual_owner_identity_mismatch")
    if receipt["approval_id"] != manifest_payload["approval_id"]:
        raise ValueError("dual_owner_identity_mismatch")

    checksum = receipt["manifest_checksum"]
    if (
        type(checksum) is not str
        or not re.fullmatch(r"[0-9a-f]{64}", checksum)
        or checksum != manifest_checksum
    ):
        raise ValueError("dual_owner_manifest_mismatch")
    if (
        type(required_roster_sha256) is not str
        or not re.fullmatch(r"[0-9a-f]{64}", required_roster_sha256)
        or type(receipt["required_roster_sha256"]) is not str
        or receipt["required_roster_sha256"] != required_roster_sha256
    ):
        raise ValueError("dual_owner_roster_checksum_mismatch")

    for field in ("generation", "expected_current_generation", "issued_at_ms", "expires_at_ms"):
        if type(receipt[field]) is not int:
            raise ValueError("dual_owner_integer_claim_invalid")
    for field in ("generation", "expected_current_generation"):
        if receipt[field] != manifest_payload[field]:
            raise ValueError("dual_owner_generation_mismatch")

    issued = receipt["issued_at_ms"]
    expires = receipt["expires_at_ms"]
    if (
        type(now_ms) is not int
        or issued <= 0
        or expires <= issued
        or expires - issued > MAX_LIFETIME_MS
        or now_ms < issued - 15_000
        or now_ms >= expires
        or now_ms - issued > MAX_LIFETIME_MS
    ):
        raise ValueError("dual_owner_receipt_stale")
    if type(receipt["nonce"]) is not str or not re.fullmatch(r"[0-9a-f]{32}", receipt["nonce"]):
        raise ValueError("dual_owner_nonce_invalid")

    message = signing_message(receipt)
    owner_signature = _decode_signature(receipt["owner_signature"], "owner_signature")
    security_signature = _decode_signature(
        receipt["security_signature"], "security_signature"
    )
    try:
        owner_key.verify(owner_signature, message)
    except InvalidSignature as exc:
        raise ValueError("dual_owner_owner_signature_invalid") from exc
    try:
        security_key.verify(security_signature, message)
    except InvalidSignature as exc:
        raise ValueError("dual_owner_security_signature_invalid") from exc
    return hashlib.sha256(_canonical(receipt)).hexdigest()


def verify_rooted_dual_receipt(
    manifest: Any,
    receipt: dict[str, Any],
    *,
    required_roster_sha256: str,
    now_ms: int,
) -> str:
    """Production-shaped entrypoint: load only the two fixed root-owned anchors."""
    owner_key, security_key = load_dual_trust_anchors()
    return verify_dual_receipt(
        manifest,
        receipt,
        owner_key,
        security_key,
        required_roster_sha256=required_roster_sha256,
        now_ms=now_ms,
    )
