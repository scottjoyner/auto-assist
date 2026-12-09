"""Explicit remote-witness construction for the trusted core deployment.

All credential and trust material is provisioned out of band. This module
loads it from owner-private files, never creates or rotates credentials, never
seeds a witness, and fails closed if the local ledger and remote witness do
not already agree. The remote witness must be independently administered.
"""
from __future__ import annotations

import ipaddress
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .core_deployment_bootstrap import bootstrap_core_application
from .core_endpoint_harnesses import CORE_HARNESSES
from .core_startup import CoreStartupHold
from .core_witnessed_terminal import CoreWitnessedTerminalStore
from .executor_security import ExecutorTokenCodec
from .inference_attempt_recovery import RecoverableWitnessedAttemptLedger
from .inference_attempt_witness_http import HttpAttemptWitness


@dataclass(frozen=True)
class RemoteWitnessConfig:
    """Paths and identifiers provisioned by the deployment owner."""

    base_url: str
    client_id: str
    secret_file: Path
    ca_file: Path
    witness_public_key_file: Path
    ledger_path: Path
    authority_id: str
    capsule_directory: Path
    terminal_key_file: Path
    timeout_seconds: float = 2.0
    test_only_allow_loopback: bool = False


@dataclass
class RemoteWitnessRuntime:
    authority: RecoverableWitnessedAttemptLedger
    terminal_store: CoreWitnessedTerminalStore
    witness_client: HttpAttemptWitness

    def close(self) -> None:
        self.witness_client.close()


def _open_regular(path: Path, *, private: bool, minimum: int, maximum: int) -> bytes:
    path = Path(path)
    if not path.is_absolute():
        raise CoreStartupHold("remote witness file path must be absolute")
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
        with os.fdopen(fd, "rb", closefd=True) as handle:
            info = os.fstat(handle.fileno())
            forbidden = 0o077 if private else 0o022
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_mode & forbidden or info.st_nlink != 1
                    or not minimum <= info.st_size <= maximum):
                raise CoreStartupHold("remote witness file custody invalid")
            raw = handle.read(maximum + 1)
            if len(raw) != info.st_size or not minimum <= len(raw) <= maximum:
                raise CoreStartupHold("remote witness file size invalid")
            return raw
    except CoreStartupHold:
        raise
    except OSError:
        raise CoreStartupHold("remote witness file unavailable") from None


def _validate_private_regular_file(path: Path) -> None:
    path = Path(path)
    if not path.is_absolute():
        raise CoreStartupHold("remote witness file path must be absolute")
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o077 or info.st_nlink != 1 or info.st_size <= 0):
                raise CoreStartupHold("remote witness file custody invalid")
        finally:
            os.close(fd)
    except CoreStartupHold:
        raise
    except OSError:
        raise CoreStartupHold("remote witness file unavailable") from None


def _validate_private_directory(path: Path) -> None:
    path = Path(path)
    if not path.is_absolute():
        raise CoreStartupHold("remote witness directory path must be absolute")
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o077):
                raise CoreStartupHold("remote witness directory custody invalid")
        finally:
            os.close(fd)
    except CoreStartupHold:
        raise
    except OSError:
        raise CoreStartupHold("remote witness directory unavailable") from None


def _is_loopback_endpoint(base_url: str) -> bool:
    parsed = urlsplit(str(base_url).strip().rstrip("/"))
    host = (parsed.hostname or "").rstrip(".").lower()
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    mapped = getattr(address, "ipv4_mapped", None)
    return address.is_loopback or (mapped is not None and mapped.is_loopback)


def _load_witness_key(path: Path) -> Ed25519PublicKey:
    raw = _open_regular(path, private=True, minimum=32, maximum=4096)
    try:
        key = (Ed25519PublicKey.from_public_bytes(raw) if len(raw) == 32
               else serialization.load_pem_public_key(raw))
    except Exception:
        raise CoreStartupHold("pinned witness public key invalid") from None
    if not isinstance(key, Ed25519PublicKey):
        raise CoreStartupHold("pinned witness key must be Ed25519")
    return key


def create_remote_witness_runtime(
    config: RemoteWitnessConfig,
    verifier: ExecutorTokenCodec,
) -> RemoteWitnessRuntime:
    """Construct the authority only from explicit owner-provisioned material.

    Construction performs a real authenticated witness read through the
    terminal-store startup check. There is no local-witness fallback, auto-seed,
    credential generation, or schema migration.
    """
    if type(config) is not RemoteWitnessConfig:
        raise CoreStartupHold("explicit remote witness configuration required")
    if (not isinstance(verifier, ExecutorTokenCodec) or verifier.private_key is not None
            or verifier.public_key is None):
        raise CoreStartupHold("public-only executor claim verifier required")
    if (type(config.authority_id) is not str or not 1 <= len(config.authority_id) <= 160
            or any(char.isspace() for char in config.authority_id)):
        raise CoreStartupHold("remote witness authority identifier invalid")
    if type(config.test_only_allow_loopback) is not bool:
        raise CoreStartupHold("remote witness loopback policy invalid")
    if _is_loopback_endpoint(config.base_url) and not config.test_only_allow_loopback:
        raise CoreStartupHold("loopback remote witness endpoint is test-only")

    ledger_path = Path(config.ledger_path)
    capsule_directory = Path(config.capsule_directory)
    secret_file = Path(config.secret_file)
    ca_file = Path(config.ca_file)
    witness_public_key_file = Path(config.witness_public_key_file)
    terminal_key_file = Path(config.terminal_key_file)
    _validate_private_directory(ledger_path.parent)
    _validate_private_regular_file(ledger_path)
    _validate_private_directory(capsule_directory)
    for private_file in (secret_file, witness_public_key_file, terminal_key_file):
        _validate_private_directory(private_file.parent)
    _validate_private_directory(ca_file.parent)
    _open_regular(ca_file, private=False, minimum=1, maximum=1024 * 1024)
    terminal_key = _open_regular(terminal_key_file, private=True, minimum=32, maximum=32)
    witness_key = _load_witness_key(witness_public_key_file)

    client = None
    try:
        client = HttpAttemptWitness(
            base_url=config.base_url,
            client_id=config.client_id,
            secret_file=secret_file,
            ca_file=ca_file,
            timeout_seconds=config.timeout_seconds,
        )
        authority = RecoverableWitnessedAttemptLedger(
            ledger_path,
            config.authority_id,
            verifier,
            witness=client,
            witness_key=witness_key,
            capsule_directory=capsule_directory,
        )
        terminal_store = CoreWitnessedTerminalStore(authority, terminal_key)
        return RemoteWitnessRuntime(authority, terminal_store, client)
    except Exception:
        if client is not None:
            client.close()
        raise CoreStartupHold("remote witness authority bootstrap held") from None


def bootstrap_core_application_with_remote_witness(
    app,
    *,
    required_aliases,
    witness_config: RemoteWitnessConfig,
    verifier: ExecutorTokenCodec,
    **dependencies,
):
    """Bind the reviewed core composition and close the HTTPS client on shutdown."""
    state = app.state
    if (not isinstance(required_aliases, (tuple, list)) or not required_aliases
            or any(type(alias) is not str or alias not in CORE_HARNESSES
                   for alias in required_aliases)
            or len(set(required_aliases)) != len(required_aliases)):
        raise CoreStartupHold("invalid required native targets")
    if (hasattr(state, "_assistx_core_remote_witness_runtime")
            or hasattr(state, "_assistx_core_startup_binding")
            or getattr(state, "_assistx_core_startup_sealed", False)):
        raise CoreStartupHold("core remote-witness startup binding already installed")
    if "authority" in dependencies or "terminal_store" in dependencies:
        raise CoreStartupHold("remote witness owns authority and terminal-store construction")
    router = getattr(app, "router", None)
    shutdown_handlers = getattr(router, "on_shutdown", None)
    if not isinstance(shutdown_handlers, list):
        raise CoreStartupHold("application shutdown lifecycle hook required")

    runtime = create_remote_witness_runtime(witness_config, verifier)
    try:
        bootstrap_core_application(
            app,
            required_aliases=required_aliases,
            authority=runtime.authority,
            terminal_store=runtime.terminal_store,
            **dependencies,
        )
        shutdown_handlers.append(runtime.close)
        state._assistx_core_remote_witness_runtime = runtime
        return app
    except Exception:
        runtime.close()
        if hasattr(state, "_assistx_core_startup_binding"):
            delattr(state, "_assistx_core_startup_binding")
        raise CoreStartupHold("remote-witness deployment bootstrap held") from None