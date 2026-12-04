"""Systemd socket-activated TPM-backed monotonic-anchor service.

The service is intentionally non-enrolling: its database, signing key, TPM NV
indices and nonzero genesis pin must already exist. TPM writes and recovery are
blocked unless a root-managed configuration explicitly authorizes advancement.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import stat
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from fastapi import Request

from assistx.heavy_task_queue import QueueUnavailable
from assistx.heavy_tombstone_monotonic_anchor import (
    SQLiteMonotonicAnchorStore,
    create_anchor_app,
)
from assistx.heavy_tombstone_tpm_nv_anchor import (
    TPM2ToolsCommandRunner,
    TPM2ToolsEKIdentityReader,
    TPMGuardedMonotonicAnchor,
    TPMNVExtendAccumulator,
    TPMNVMonotonicCounter,
)
from assistx.heavy_tombstone_witness import PinnedWitnessKey

DEFAULT_CONFIG_PATH = Path("/etc/assistx-anchor/anchor.json")
MAX_CONFIG_BYTES = 16 * 1024
MAX_CLIENT_CERT_HEADER_BYTES = 32 * 1024
_HANDLE_MIN = 0x01000000
_HANDLE_MAX = 0x01FFFFFF
_ANCHOR_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}\Z")
_KEY_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_EXPECTED_CONFIG_KEYS = {
    "schema_version",
    "anchor_id",
    "anchor_key_id",
    "database_path",
    "private_key_path",
    "witness_key_id",
    "witness_public_key_hex",
    "witness_fingerprint_sha256",
    "owner_auth_file",
    "counter_nv_index",
    "extend_nv_index",
    "genesis_extend_sha256",
    "tpm_tcti",
    "tpm_ek_algorithm",
    "tpm_ek_public_sha256",
    "authorized_client_cert_sha256",
    "tpm_advancement_authorized",
}


@dataclass(frozen=True)
class AnchorServiceConfig:
    anchor_id: str
    anchor_key_id: str
    database_path: Path
    private_key_path: Path
    pinned_witness_key: PinnedWitnessKey
    owner_auth_file: Path
    counter_nv_index: int
    extend_nv_index: int
    genesis_extend_value: bytes
    tpm_tcti: str
    tpm_ek_algorithm: str
    tpm_ek_public_sha256: str
    authorized_client_cert_sha256: str
    tpm_advancement_authorized: bool


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate service configuration key")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant: {value}")


def _read_root_managed_config(
    path: str | Path,
    *,
    expected_uid: int = 0,
    expected_gid: int | None = None,
) -> bytes:
    """Read a root-owned, service-group-readable config without following links."""
    target = Path(path)
    if not target.is_absolute():
        raise ValueError("absolute anchor service configuration path required")
    if expected_gid is None:
        expected_gid = os.getegid()
    try:
        parent = target.parent.lstat()
        parent_resolved = target.parent.resolve(strict=True)
        before = target.lstat()
    except OSError as exc:
        raise QueueUnavailable("anchor service configuration unavailable") from exc
    if (
        not stat.S_ISDIR(parent.st_mode)
        or parent.st_uid != expected_uid
        or parent.st_gid != expected_gid
        or parent.st_mode & 0o027
        or parent_resolved != target.parent
        or not stat.S_ISREG(before.st_mode)
        or before.st_uid != expected_uid
        or before.st_gid != expected_gid
        or stat.S_IMODE(before.st_mode) != 0o640
        or before.st_nlink != 1
        or before.st_size > MAX_CONFIG_BYTES
    ):
        raise QueueUnavailable("anchor service configuration custody invalid")
    try:
        fd = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
    except OSError as exc:
        raise QueueUnavailable("anchor service configuration open rejected") from exc
    try:
        after = os.fstat(fd)
        if (
            not stat.S_ISREG(after.st_mode)
            or after.st_dev != before.st_dev
            or after.st_ino != before.st_ino
            or after.st_uid != expected_uid
            or after.st_gid != expected_gid
            or stat.S_IMODE(after.st_mode) != 0o640
            or after.st_nlink != 1
            or after.st_size > MAX_CONFIG_BYTES
        ):
            raise QueueUnavailable("anchor service configuration changed during open")
        raw = os.read(fd, MAX_CONFIG_BYTES + 1)
    finally:
        os.close(fd)
    if not raw or len(raw) > MAX_CONFIG_BYTES or len(raw) != before.st_size:
        raise QueueUnavailable("anchor service configuration size invalid")
    return raw


def parse_service_config(value: Mapping[str, Any]) -> AnchorServiceConfig:
    if not isinstance(value, Mapping) or set(value) != _EXPECTED_CONFIG_KEYS:
        raise ValueError("anchor service configuration schema mismatch")
    if type(value["schema_version"]) is not int or value["schema_version"] != 1:
        raise ValueError("unsupported anchor service configuration version")
    anchor_id = value["anchor_id"]
    anchor_key_id = value["anchor_key_id"]
    witness_key_id = value["witness_key_id"]
    if not isinstance(anchor_id, str) or _ANCHOR_ID.fullmatch(anchor_id) is None:
        raise ValueError("invalid anchor service identity")
    if not isinstance(anchor_key_id, str) or _KEY_ID.fullmatch(anchor_key_id) is None:
        raise ValueError("invalid anchor signing key identity")
    if not isinstance(witness_key_id, str) or _KEY_ID.fullmatch(witness_key_id) is None:
        raise ValueError("invalid witness signing key identity")

    public_hex = value["witness_public_key_hex"]
    witness_fingerprint = value["witness_fingerprint_sha256"]
    if not isinstance(public_hex, str) or re.fullmatch(r"[0-9a-f]{64}", public_hex) is None:
        raise ValueError("invalid pinned witness public key encoding")
    if not isinstance(witness_fingerprint, str) or _SHA256.fullmatch(witness_fingerprint) is None:
        raise ValueError("invalid pinned witness fingerprint")
    public_bytes = bytes.fromhex(public_hex)
    if not hmac.compare_digest(hashlib.sha256(public_bytes).hexdigest(), witness_fingerprint):
        raise ValueError("pinned witness key fingerprint mismatch")
    pinned_witness = PinnedWitnessKey(witness_key_id, public_bytes, witness_fingerprint)

    paths: dict[str, Path] = {}
    for key in ("database_path", "private_key_path", "owner_auth_file"):
        raw_path = value[key]
        if not isinstance(raw_path, str) or not raw_path.startswith("/") or "\x00" in raw_path:
            raise ValueError(f"invalid absolute path: {key}")
        paths[key] = Path(raw_path)

    def handle(key: str) -> int:
        raw_handle = value[key]
        if not isinstance(raw_handle, str):
            raise ValueError(f"invalid TPM NV handle: {key}")
        try:
            result = int(raw_handle, 0)
        except ValueError as exc:
            raise ValueError(f"invalid TPM NV handle: {key}") from exc
        if not _HANDLE_MIN <= result <= _HANDLE_MAX:
            raise ValueError(f"TPM NV handle outside owner range: {key}")
        return result

    counter_index = handle("counter_nv_index")
    extend_index = handle("extend_nv_index")
    if counter_index == extend_index:
        raise ValueError("TPM counter and extend indices must be distinct")

    genesis_hex = value["genesis_extend_sha256"]
    if not isinstance(genesis_hex, str) or _SHA256.fullmatch(genesis_hex) is None or genesis_hex == "0" * 64:
        raise ValueError("invalid nonzero TPM genesis digest pin")
    tcti = value["tpm_tcti"]
    if tcti != "device:/dev/tpmrm0":
        raise ValueError("anchor service is pinned to device:/dev/tpmrm0")
    ek_algorithm = value["tpm_ek_algorithm"]
    ek_fingerprint = value["tpm_ek_public_sha256"]
    if not isinstance(ek_algorithm, str) or ek_algorithm not in {"rsa", "ecc"}:
        raise ValueError("TPM EK algorithm must be rsa or ecc")
    if not isinstance(ek_fingerprint, str) or _SHA256.fullmatch(ek_fingerprint) is None:
        raise ValueError("invalid pinned TPM EK public-key fingerprint")
    client_fingerprint = value["authorized_client_cert_sha256"]
    if not isinstance(client_fingerprint, str) or _SHA256.fullmatch(client_fingerprint) is None:
        raise ValueError("invalid authorized client certificate fingerprint")
    if type(value["tpm_advancement_authorized"]) is not bool:
        raise ValueError("TPM advancement authorization must be an explicit boolean")

    return AnchorServiceConfig(
        anchor_id=anchor_id,
        anchor_key_id=anchor_key_id,
        database_path=paths["database_path"],
        private_key_path=paths["private_key_path"],
        pinned_witness_key=pinned_witness,
        owner_auth_file=paths["owner_auth_file"],
        counter_nv_index=counter_index,
        extend_nv_index=extend_index,
        genesis_extend_value=bytes.fromhex(genesis_hex),
        tpm_tcti=tcti,
        tpm_ek_algorithm=ek_algorithm,
        tpm_ek_public_sha256=ek_fingerprint,
        authorized_client_cert_sha256=client_fingerprint,
        tpm_advancement_authorized=value["tpm_advancement_authorized"],
    )


def load_service_config(
    path: str | Path = DEFAULT_CONFIG_PATH,
    *,
    expected_uid: int = 0,
    expected_gid: int | None = None,
) -> AnchorServiceConfig:
    raw = _read_root_managed_config(path, expected_uid=expected_uid, expected_gid=expected_gid)
    try:
        decoded = json.loads(
            raw.decode("utf-8", "strict"),
            object_pairs_hook=_reject_duplicate_json_keys,
            parse_constant=_reject_json_constant,
        )
    except (ValueError, UnicodeError, TypeError, RecursionError) as exc:
        raise QueueUnavailable("anchor service configuration JSON invalid") from exc
    if not isinstance(decoded, dict):
        raise QueueUnavailable("anchor service configuration root must be an object")
    try:
        return parse_service_config(decoded)
    except (TypeError, ValueError) as exc:
        raise QueueUnavailable("anchor service configuration values invalid") from exc


def make_mtls_authorizer(expected_fingerprint_sha256: str):
    """Authorize only the pinned mTLS leaf certificate forwarded over the UDS.

    The UDS filesystem permissions admit only the reverse-proxy group. The
    reverse proxy must require client certificates and overwrite both headers;
    direct TCP clients cannot reach this application.
    """
    if not isinstance(expected_fingerprint_sha256, str) or _SHA256.fullmatch(expected_fingerprint_sha256) is None:
        raise ValueError("invalid pinned mTLS client certificate fingerprint")

    def authorize(request: Request) -> bool:
        # Uvicorn's Unix-domain socket ASGI scope has no IP peer. A TCP scope,
        # including loopback, is rejected so callers cannot spoof proxy headers.
        if request.scope.get("client") is not None:
            return False
        if request.headers.get("x-assistx-client-verify") != "SUCCESS":
            return False
        escaped_cert = request.headers.get("x-assistx-client-cert")
        if not isinstance(escaped_cert, str) or not escaped_cert or len(escaped_cert) > MAX_CLIENT_CERT_HEADER_BYTES:
            return False
        try:
            cert_pem = urllib.parse.unquote_to_bytes(escaped_cert)
            certificate = x509.load_pem_x509_certificate(cert_pem)
            actual = certificate.fingerprint(hashes.SHA256()).hex()
        except (ValueError, TypeError, UnicodeError):
            return False
        return hmac.compare_digest(actual, expected_fingerprint_sha256)

    return authorize


def build_anchor_app(config: AnchorServiceConfig, *, runner: Any | None = None):
    """Build the guarded app from pre-existing state; never enroll or provision."""
    command_runner = runner or TPM2ToolsCommandRunner(tcti=config.tpm_tcti)
    actual_ek_fingerprint = TPM2ToolsEKIdentityReader(
        runner=command_runner,
        algorithm=config.tpm_ek_algorithm,
    ).read_public_key_sha256()
    if not hmac.compare_digest(actual_ek_fingerprint, config.tpm_ek_public_sha256):
        raise QueueUnavailable("TPM EK public-key fingerprint does not match the independently pinned device identity")
    store = SQLiteMonotonicAnchorStore.from_private_key_file(
        config.database_path,
        anchor_id=config.anchor_id,
        private_key_path=config.private_key_path,
        pinned_witness_key=config.pinned_witness_key,
        authorize=lambda key_id: hmac.compare_digest(key_id, config.anchor_key_id),
    )
    if store.key_id != config.anchor_key_id:
        raise QueueUnavailable("anchor service signing key pin mismatch")
    counter = TPMNVMonotonicCounter(
        nv_index=config.counter_nv_index,
        owner_auth_file=config.owner_auth_file,
        runner=command_runner,
    )
    accumulator = TPMNVExtendAccumulator(
        nv_index=config.extend_nv_index,
        owner_auth_file=config.owner_auth_file,
        runner=command_runner,
    )
    guarded = TPMGuardedMonotonicAnchor(
        store,
        counter=counter,
        digest_accumulator=accumulator,
        genesis_extend_value=config.genesis_extend_value,
        authorize_tpm_advance=lambda: config.tpm_advancement_authorized,
    )
    # Fail before the socket is served if the TPM is unavailable, the pin is
    # wrong, or interrupted recovery would need an unauthorized NV advancement.
    guarded.read_latest()
    return create_anchor_app(
        guarded,
        authorize_request=make_mtls_authorizer(config.authorized_client_cert_sha256),
    )


def validate_systemd_socket_activation(environ: Mapping[str, str] | None = None, *, pid: int | None = None) -> None:
    values = os.environ if environ is None else environ
    expected_pid = os.getpid() if pid is None else pid
    if values.get("LISTEN_PID") != str(expected_pid) or values.get("LISTEN_FDS") != "1":
        raise RuntimeError("anchor service must start from exactly one systemd socket-activation fd")


def main() -> None:
    import uvicorn

    validate_systemd_socket_activation()
    config_path = os.environ.get("ASSISTX_ANCHOR_CONFIG", str(DEFAULT_CONFIG_PATH))
    config = load_service_config(config_path)
    app = build_anchor_app(config)
    uvicorn.run(
        app,
        fd=3,
        workers=1,
        reload=False,
        proxy_headers=False,
        access_log=False,
        server_header=False,
        log_level="info",
        lifespan="off",
    )


if __name__ == "__main__":
    main()
