#!/usr/bin/env python3
"""Create and deliberately set Deathstar's graph-witness TPM owner authorization.

This is an operator ceremony, not a service startup hook. The `generate`
subcommand creates one root-only 256-bit credential file and never overwrites
an existing file. The `set` subcommand changes only the currently-empty owner
hierarchy authorization, after explicit confirmation and a fresh physical
TPM identity/capability check. It never changes lockout or endorsement auth,
never defines or modifies NV, and never installs a service.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import re
import secrets
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from preflight_graph_checkpoint_tpm_extend import (  # noqa: E402
    CAPABILITY_QUERIES,
    PreflightError,
    check_device_access,
    parse_capabilities,
    run_getcap,
)

from assistx.tpm_tool_custody import (  # noqa: E402
    TPMToolCustodyError,
    resolve_tpm_tool,
)

EXPECTED_HOSTNAME = "deathstar-XPS-8920"
EXPECTED_MANUFACTURER = "INTC"
EXPECTED_FIRMWARE_1 = "0xB0008"
EXPECTED_FIRMWARE_2 = "0x320D62"
DEFAULT_AUTH_FILE = Path("/etc/assistx-witness/owner.auth")
AUTH_BYTES = 32
GENERATE_CONFIRMATION = "CREATE-ROOT-ONLY-OWNER-AUTH"
SET_CONFIRMATION = "SET-EMPTY-OWNER-AUTH-ON-DEATHSTAR"
BACKUP_CONFIRMATION = "OFFLINE-BACKUP-VERIFIED"


class CeremonyHold(RuntimeError):
    """The physical TPM owner-auth ceremony must not proceed."""


def _check_root() -> None:
    if os.geteuid() != 0:
        raise CeremonyHold("run this operator ceremony as root")


def _check_host() -> None:
    if platform.node() != EXPECTED_HOSTNAME:
        raise CeremonyHold(
            f"host identity mismatch; expected {EXPECTED_HOSTNAME}"
        )


def _check_credential_directory(*, create: bool) -> None:
    etc = Path("/etc")
    try:
        # Some supported Ubuntu/container layouts expose /etc as a symlink
        # to a root-owned immutable system directory. Validate the resolved
        # directory rather than rejecting that distro layout outright.
        etc_stat = etc.stat()
    except OSError as exc:
        raise CeremonyHold("/etc is unavailable") from exc
    if (not stat.S_ISDIR(etc_stat.st_mode) or etc_stat.st_uid != 0
            or etc_stat.st_mode & 0o022):
        raise CeremonyHold("/etc must be a root-owned, non-writable, real directory")

    directory = DEFAULT_AUTH_FILE.parent
    try:
        directory_stat = directory.lstat()
    except FileNotFoundError:
        if not create:
            raise CeremonyHold("owner authorization directory is absent")
        try:
            os.mkdir(directory, 0o700)
        except FileExistsError:
            pass
        except OSError as exc:
            raise CeremonyHold("cannot create owner authorization directory") from exc
        directory_stat = directory.lstat()
    except OSError as exc:
        raise CeremonyHold("owner authorization directory is unavailable") from exc

    if (not stat.S_ISDIR(directory_stat.st_mode)
            or directory_stat.st_uid != 0 or directory_stat.st_gid != 0
            or stat.S_IMODE(directory_stat.st_mode) != 0o700):
        raise CeremonyHold(
            "owner authorization directory must be a real root:root directory with mode 0700"
        )


def generate_owner_auth_file() -> dict:
    _check_root()
    _check_host()
    _check_credential_directory(create=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW
    try:
        fd = os.open(DEFAULT_AUTH_FILE, flags, 0o600)
    except FileExistsError as exc:
        raise CeremonyHold("owner authorization file already exists; refusing overwrite") from exc
    except OSError as exc:
        raise CeremonyHold("cannot create owner authorization file safely") from exc

    created = False
    try:
        os.fchown(fd, 0, 0)
        os.fchmod(fd, 0o600)
        secret = secrets.token_bytes(AUTH_BYTES)
        view = memoryview(secret)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise CeremonyHold("short write creating owner authorization file")
            view = view[written:]
        os.fsync(fd)
        created = True
    finally:
        os.close(fd)
        if not created:
            try:
                DEFAULT_AUTH_FILE.unlink()
            except FileNotFoundError:
                pass

    directory_fd = os.open(
        DEFAULT_AUTH_FILE.parent,
        os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW,
    )
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)

    return {
        "action": "generate-owner-auth",
        "status": "PASS",
        "host": EXPECTED_HOSTNAME,
        "credential_path": str(DEFAULT_AUTH_FILE),
        "credential_bytes": AUTH_BYTES,
        "credential_owner": "root:root",
        "credential_mode": "0600",
        "directory_owner": "root:root",
        "directory_mode": "0700",
        "overwrite": False,
        "secret_contents_recorded": False,
    }


def validate_owner_auth_stat(info) -> None:
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
            or info.st_gid != 0 or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_nlink != 1 or info.st_size != AUTH_BYTES):
        raise CeremonyHold(
            "owner authorization file must be root:root, mode 0600, single-link, exactly 32 bytes"
        )


def validate_owner_auth_file(path: Path) -> Path:
    if path != DEFAULT_AUTH_FILE:
        raise CeremonyHold(f"owner authorization must be stored at {DEFAULT_AUTH_FILE}")
    _check_credential_directory(create=False)
    try:
        path_info = path.lstat()
    except OSError as exc:
        raise CeremonyHold("owner authorization file cannot be inspected safely") from exc
    if not stat.S_ISREG(path_info.st_mode):
        raise CeremonyHold("owner authorization file must be a regular file")
    try:
        fd = os.open(
            path,
            os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK,
        )
    except OSError as exc:
        raise CeremonyHold("owner authorization file cannot be opened safely") from exc
    try:
        info = os.fstat(fd)
        validate_owner_auth_stat(info)
        if (info.st_dev, info.st_ino) != (path_info.st_dev, path_info.st_ino):
            raise CeremonyHold("owner authorization path changed during secure open")
        # Read only enough to prove the file is exactly 32 bytes. Never log,
        # return, hash, or otherwise expose the authorization value.
        content = os.read(fd, AUTH_BYTES + 1)
        if len(content) != AUTH_BYTES:
            raise CeremonyHold("owner authorization file length changed during validation")
    finally:
        os.close(fd)
    return path


def _env(device: str) -> dict[str, str]:
    return {
        "PATH": os.defpath,
        "LANG": "C",
        "LC_ALL": "C",
        "TPM2TOOLS_TCTI": f"device:{device}",
    }


def _run(
    tool: str, args: list[str], env: dict[str, str], *, timeout: int = 20,
    pass_fds: tuple[int, ...] = (),
) -> bytes:
    try:
        executable = resolve_tpm_tool(tool, label=tool)
    except TPMToolCustodyError as exc:
        raise CeremonyHold(str(exc)) from exc
    try:
        result = subprocess.run(
            [executable, *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            check=False,
            close_fds=True,
            pass_fds=pass_fds,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CeremonyHold(f"TPM utility unavailable or timed out: {tool}") from exc
    if result.returncode != 0:
        raise CeremonyHold(f"TPM operation failed: {tool} exit={result.returncode}")
    return result.stdout


def read_physical_preflight(device: str) -> dict:
    try:
        access = check_device_access(device)
        outputs = {
            capability: run_getcap(device, capability)
            for capability in CAPABILITY_QUERIES
        }
        tpm = parse_capabilities(
            outputs["properties-fixed"],
            outputs["algorithms"],
            outputs["commands"],
            outputs["handles-nv-index"],
            outputs["properties-variable"],
        )
    except PreflightError as exc:
        raise CeremonyHold(f"read-only TPM preflight failed: {exc}") from exc

    return {
        "device_access": access,
        "tpm": tpm,
        "status": "PASS" if tpm["application_range_clear"] else "HOLD",
    }


def validate_deathstar_tpm_identity(report: dict) -> dict:
    """Validate the qualified Deathstar TPM without requiring an empty NV range."""
    tpm = report["tpm"]
    if (tpm["family"] != "2.0"
            or tpm["manufacturer"] != EXPECTED_MANUFACTURER
            or tpm["firmware_version_1"] != EXPECTED_FIRMWARE_1
            or tpm["firmware_version_2"] != EXPECTED_FIRMWARE_2
            or not tpm["sha256_supported"]
            or not tpm["required_commands_supported"]
            or not tpm["nv_extend_digest_size_supported"]):
        raise CeremonyHold("physical TPM identity or required capability does not match the qualified Deathstar device")
    hierarchy = tpm["hierarchy_auth"]
    if hierarchy is None:
        raise CeremonyHold("TPM hierarchy authorization state is unavailable")
    if not hierarchy["lockout_auth_set"]:
        raise CeremonyHold("lockoutAuthSet is false; refusing owner-auth ceremony")
    if hierarchy["in_lockout"]:
        raise CeremonyHold("TPM is in dictionary-attack lockout; refusing owner-auth ceremony")
    return hierarchy


def validate_deathstar_tpm(report: dict, *, expect_owner_auth_set: bool) -> None:
    if report["status"] != "PASS":
        raise CeremonyHold("reserved NV application range is not clear")
    hierarchy = validate_deathstar_tpm_identity(report)
    if hierarchy["owner_auth_set"] is not expect_owner_auth_set:
        expected = "set" if expect_owner_auth_set else "unset"
        raise CeremonyHold(f"ownerAuthSet must be {expected}; refusing an unexpected hierarchy state")


def parse_transient_handles(output: bytes) -> list[str]:
    try:
        text = output.decode("ascii", errors="strict")
    except UnicodeDecodeError as exc:
        raise CeremonyHold("TPM transient-handle inventory is not ASCII") from exc
    handles: list[str] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        match = re.fullmatch(r"\s*-\s+(0x[0-9a-fA-F]{8})\s*", line)
        if match is None:
            raise CeremonyHold("TPM transient-handle inventory is malformed")
        value = int(match.group(1), 16)
        if not 0x80000000 <= value <= 0x80FFFFFF:
            raise CeremonyHold("TPM transient-handle inventory contains a non-transient handle")
        handle = f"0x{value:08x}"
        if handle in handles:
            raise CeremonyHold("TPM transient-handle inventory contains a duplicate handle")
        handles.append(handle)
    return sorted(handles)


def read_transient_handles(env: dict[str, str]) -> list[str]:
    return parse_transient_handles(_run("tpm2_getcap", ["handles-transient"], env))


def verify_owner_auth_works(auth_file: Path, env: dict[str, str]) -> None:
    # The ceremony is restricted to /dev/tpmrm0. The resource manager saves
    # and releases this client's transient primary when tpm2_createprimary
    # exits. A context file is not a valid tpm2_flushcontext argument; that
    # utility accepts a live handle (or a session context), not an object
    # context file. Never use flush-all here because it could disturb another
    # TPM client.
    before = read_transient_handles(env)
    if before:
        raise CeremonyHold(
            "TPM already has visible transient objects; refusing to disturb another client"
        )

    with tempfile.TemporaryDirectory(
        prefix="assistx-owner-auth-verify-", dir="/run"
    ) as directory:
        context = Path(directory) / "owner-primary.ctx"
        _run("tpm2_createprimary", [
            "-C", "owner",
            "-P", "file:" + str(auth_file),
            "-G", "ecc",
            "-g", "sha256",
            "-c", str(context),
        ], env)
        if not context.is_file():
            raise CeremonyHold("owner authorization was accepted but primary context was not created")
        after = read_transient_handles(env)
        if after:
            raise CeremonyHold(
                "resource manager did not release the transient primary; preserving all TPM handles and holding"
            )


def verify_owner_auth_bytes_works(auth: bytes, env: dict[str, str]) -> None:
    """Prove a candidate auth value with a memory-only fd, before publishing it."""
    if len(auth) != AUTH_BYTES:
        raise CeremonyHold("owner authorization proof requires exactly 32 bytes")
    memfd_create = getattr(os, "memfd_create", None)
    if memfd_create is None:
        raise CeremonyHold("anonymous memory-file support is required for safe credential proof")
    fd = None
    try:
        fd = memfd_create("assistx-owner-auth-proof", getattr(os, "MFD_CLOEXEC", 0))
        os.fchmod(fd, 0o600)
        view = memoryview(auth)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise CeremonyHold("short write staging owner authorization in anonymous memory")
            view = view[written:]
        os.lseek(fd, 0, os.SEEK_SET)
    except (OSError, CeremonyHold) as exc:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if isinstance(exc, CeremonyHold):
            raise
        raise CeremonyHold("cannot stage owner authorization in anonymous memory") from exc

    try:
        before = read_transient_handles(env)
        if before:
            raise CeremonyHold(
                "TPM already has visible transient objects; refusing to disturb another client"
            )
        with tempfile.TemporaryDirectory(
            prefix="assistx-owner-auth-proof-", dir="/run"
        ) as directory:
            context = Path(directory) / "owner-primary.ctx"
            _run("tpm2_createprimary", [
                "-C", "owner",
                "-P", f"file:/proc/self/fd/{fd}",
                "-G", "ecc",
                "-g", "sha256",
                "-c", str(context),
            ], env, pass_fds=(fd,))
            if not context.is_file():
                raise CeremonyHold("owner authorization was accepted but primary context was not created")
            after = read_transient_handles(env)
            if after:
                raise CeremonyHold(
                    "resource manager did not release the transient primary; preserving all TPM handles and holding"
                )
    finally:
        os.close(fd)


def set_owner_auth(device: str, auth_file: Path) -> dict:
    if device != "/dev/tpmrm0":
        raise CeremonyHold(
            "owner-auth ceremony requires /dev/tpmrm0 so the resource manager can release transient objects"
        )
    auth_file = validate_owner_auth_file(auth_file)
    before = read_physical_preflight(device)
    validate_deathstar_tpm(before, expect_owner_auth_set=False)

    # The old hierarchy authorization is explicitly the empty value. The new
    # value is read by tpm2-tools from the protected file, never argv/stdin.
    try:
        _run("tpm2_changeauth", [
            "-c", "owner",
            "-p", "file:/dev/null",
            "file:" + str(auth_file),
        ], _env(device))
    except CeremonyHold as exc:
        raise CeremonyHold(
            "owner hierarchy change command may have succeeded despite its error; "
            "preserve the credential, re-run the read-only preflight, and never clear/reset the TPM"
        ) from exc

    try:
        after = read_physical_preflight(device)
        validate_deathstar_tpm(after, expect_owner_auth_set=True)
    except CeremonyHold as exc:
        raise CeremonyHold(
            "owner hierarchy change may have succeeded but verification is incomplete; "
            "preserve the credential and HOLD, never clear/reset the TPM"
        ) from exc

    try:
        verify_owner_auth_works(auth_file, _env(device))
    except CeremonyHold as exc:
        raise CeremonyHold(
            "ownerAuthSet=1 but credential authentication or transient cleanup failed; "
            "preserve the credential and HOLD, never clear/reset the TPM"
        ) from exc

    return {
        "action": "set-owner-auth",
        "status": "PASS",
        "host": EXPECTED_HOSTNAME,
        "tpm_manufacturer": after["tpm"]["manufacturer"],
        "tpm_firmware_version_1": after["tpm"]["firmware_version_1"],
        "tpm_firmware_version_2": after["tpm"]["firmware_version_2"],
        "owner_auth_set": after["tpm"]["hierarchy_auth"]["owner_auth_set"],
        "owner_credential_verified": True,
        "transient_primary_released_by_resource_manager": True,
        "lockout_auth_modified": False,
        "endorsement_auth_modified": False,
        "nv_index_modified": False,
        "secret_contents_recorded": False,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    generate = subparsers.add_parser("generate", help="create the root-only owner authorization file")
    generate.add_argument("--confirm-create-owner-auth", required=True)

    set_auth = subparsers.add_parser("set", help="set the currently-empty Deathstar owner hierarchy authorization")
    set_auth.add_argument("--device", choices=("/dev/tpmrm0",), default="/dev/tpmrm0")
    set_auth.add_argument("--auth-file", type=Path, default=DEFAULT_AUTH_FILE)
    set_auth.add_argument("--confirm-owner-auth-change", required=True)
    set_auth.add_argument("--confirm-offline-backup", required=True)

    args = parser.parse_args(argv)
    try:
        _check_root()
        _check_host()
        if args.command == "generate":
            if args.confirm_create_owner_auth != GENERATE_CONFIRMATION:
                raise CeremonyHold("explicit owner-auth file creation confirmation did not match")
            report = generate_owner_auth_file()
        else:
            if args.confirm_owner_auth_change != SET_CONFIRMATION:
                raise CeremonyHold("explicit Deathstar owner-auth change confirmation did not match")
            if args.confirm_offline_backup != BACKUP_CONFIRMATION:
                raise CeremonyHold("offline credential backup confirmation did not match")
            report = set_owner_auth(args.device, args.auth_file)
    except CeremonyHold as exc:
        print(json.dumps({"status": "HOLD", "reason": str(exc)}, sort_keys=True))
        return 2
    print(json.dumps(report, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
