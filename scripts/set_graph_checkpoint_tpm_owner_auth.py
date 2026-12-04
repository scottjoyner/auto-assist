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
import fcntl
import hmac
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
OWNER_AUTH_LOCK_FILENAME = ".owner.auth.lock"
OWNER_AUTH_TEMP_PREFIX = ".owner.auth.publish."
OWNER_AUTH_LEGACY_TEMP_PREFIXES = (".owner.auth.restore.",)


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
    secret = secrets.token_bytes(AUTH_BYTES)
    _publish_owner_auth_file(secret)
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
        "credential_publication": "fsynced same-directory temporary plus atomic no-replace hard link",
        "credential_lock": "exclusive flock",
        "secret_contents_recorded": False,
    }


def validate_owner_auth_stat(info) -> None:
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
            or info.st_gid != 0 or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_nlink != 1 or info.st_size != AUTH_BYTES):
        raise CeremonyHold(
            "owner authorization file must be root:root, mode 0600, single-link, exactly 32 bytes"
        )


def _open_owner_auth_lock(directory_fd: int, hold_type: type[Exception]) -> int:
    try:
        fd = os.open(
            OWNER_AUTH_LOCK_FILENAME,
            os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
            dir_fd=directory_fd,
        )
    except OSError as exc:
        raise hold_type("cannot open the private owner-auth publication lock") from exc
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_gid != 0
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1
                or info.st_size != 0):
            raise hold_type("owner-auth publication lock metadata is invalid")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise hold_type("another owner-auth publication is already in progress") from exc
        except OSError as exc:
            raise hold_type("cannot acquire the owner-auth publication lock") from exc
        return fd
    except BaseException:
        os.close(fd)
        raise


def _cleanup_stale_owner_auth_temps(
    directory_fd: int, auth_name: str, hold_type: type[Exception]
) -> None:
    removed = False
    prefixes = (OWNER_AUTH_TEMP_PREFIX, *OWNER_AUTH_LEGACY_TEMP_PREFIXES)
    for name in os.listdir(directory_fd):
        prefix = next((item for item in prefixes if name.startswith(item)), None)
        if prefix is None:
            continue
        suffix = name[len(prefix):]
        if len(suffix) != 32 or any(character not in "0123456789abcdef" for character in suffix):
            raise hold_type("a stale owner-auth publication entry has an invalid name")
        try:
            fd = os.open(
                name,
                os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=directory_fd,
            )
        except OSError as exc:
            raise hold_type("a stale owner-auth publication entry cannot be opened safely") from exc
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_gid != 0
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink not in (1, 2)
                    or info.st_size > AUTH_BYTES):
                raise hold_type("a stale owner-auth publication entry has unsafe metadata")
            try:
                target_info = os.stat(auth_name, dir_fd=directory_fd, follow_symlinks=False)
            except FileNotFoundError:
                target_info = None
            is_published_target = (
                target_info is not None
                and (target_info.st_dev, target_info.st_ino) == (info.st_dev, info.st_ino)
            )
            if (is_published_target and info.st_nlink != 2) or (
                not is_published_target and info.st_nlink != 1
            ):
                raise hold_type("a stale owner-auth publication entry has unexpected hard links")
        finally:
            os.close(fd)
        try:
            os.unlink(name, dir_fd=directory_fd)
        except OSError as exc:
            raise hold_type("cannot remove a stale owner-auth publication entry") from exc
        removed = True
    if removed:
        try:
            os.fsync(directory_fd)
        except OSError as exc:
            raise hold_type("cannot durably clean stale owner-auth publication entries") from exc


def _read_owner_auth_at(
    directory_fd: int, auth_name: str, hold_type: type[Exception]
) -> bytes:
    try:
        path_info = os.stat(auth_name, dir_fd=directory_fd, follow_symlinks=False)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise hold_type("owner authorization path cannot be inspected safely") from exc
    if not stat.S_ISREG(path_info.st_mode):
        raise hold_type("owner authorization path is not a regular file")
    try:
        fd = os.open(
            auth_name,
            os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=directory_fd,
        )
    except OSError as exc:
        raise hold_type("owner authorization file cannot be opened safely") from exc
    try:
        info = os.fstat(fd)
        try:
            validate_owner_auth_stat(info)
        except CeremonyHold as exc:
            raise hold_type("owner authorization file metadata is invalid") from exc
        if (info.st_dev, info.st_ino) != (path_info.st_dev, path_info.st_ino):
            raise hold_type("owner authorization path changed during secure open")
        value = os.read(fd, AUTH_BYTES + 1)
        if len(value) != AUTH_BYTES:
            raise hold_type("owner authorization length changed during secure read")
        return value
    finally:
        os.close(fd)


def _fsync_published_owner_auth(
    directory_fd: int, auth_name: str, hold_type: type[Exception]
) -> None:
    try:
        fd = os.open(
            auth_name,
            os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=directory_fd,
        )
    except OSError as exc:
        raise hold_type("published owner authorization cannot be reopened safely") from exc
    try:
        try:
            validate_owner_auth_stat(os.fstat(fd))
        except CeremonyHold as exc:
            raise hold_type("published owner authorization metadata is invalid") from exc
        os.fsync(fd)
        os.fsync(directory_fd)
    except OSError as exc:
        raise hold_type("cannot confirm durable owner authorization publication") from exc
    finally:
        os.close(fd)


def _publish_owner_auth_file(
    secret: bytes,
    *,
    allow_matching_existing: bool = False,
    auth_file: Path | None = None,
    check_directory=None,
    pre_publish_check=None,
    pre_link_check=None,
    hold_type: type[Exception] = CeremonyHold,
) -> bool:
    """Durably publish one 32-byte credential without exposing partial bytes."""
    target = DEFAULT_AUTH_FILE if auth_file is None else auth_file
    directory_check = _check_credential_directory if check_directory is None else check_directory
    if len(secret) != AUTH_BYTES:
        raise hold_type("owner authorization must be exactly 32 bytes")
    try:
        directory_check(create=True)
        directory_fd = os.open(
            target.parent,
            os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW,
        )
    except (CeremonyHold, OSError) as exc:
        raise hold_type("cannot establish the root-only owner authorization directory") from exc

    lock_fd = None
    try:
        lock_fd = _open_owner_auth_lock(directory_fd, hold_type)
        _cleanup_stale_owner_auth_temps(directory_fd, target.name, hold_type)
        if pre_publish_check is not None:
            try:
                pre_publish_check(directory_fd)
            except hold_type:
                raise
            except Exception as exc:
                raise hold_type("pre-publication owner-auth evidence check failed") from exc
        try:
            existing = _read_owner_auth_at(directory_fd, target.name, hold_type)
        except FileNotFoundError:
            existing = None
        if existing is not None:
            if allow_matching_existing and hmac.compare_digest(secret, existing):
                _fsync_published_owner_auth(directory_fd, target.name, hold_type)
                return False
            raise hold_type("owner authorization file already exists; refusing overwrite")

        temp_name = OWNER_AUTH_TEMP_PREFIX + secrets.token_hex(16)
        flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW
        try:
            fd = os.open(temp_name, flags, 0o600, dir_fd=directory_fd)
        except OSError as exc:
            raise hold_type("cannot create a private owner-auth publication file") from exc
        try:
            os.fchown(fd, 0, 0)
            os.fchmod(fd, 0o600)
            view = memoryview(secret)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise hold_type("short write staging owner authorization")
                view = view[written:]
            os.fsync(fd)
            try:
                validate_owner_auth_stat(os.fstat(fd))
            except CeremonyHold as exc:
                raise hold_type("staged owner authorization metadata is invalid") from exc
            if not hmac.compare_digest(os.pread(fd, AUTH_BYTES + 1, 0), secret):
                raise hold_type("staged owner authorization failed its pre-publication readback")
            if pre_link_check is not None:
                try:
                    # Recheck external evidence after the staged credential is
                    # durable and immediately before its atomic no-replace link.
                    pre_link_check(directory_fd)
                except hold_type:
                    raise
                except Exception as exc:
                    raise hold_type("final pre-publication owner-auth evidence check failed") from exc
            try:
                os.link(
                    temp_name,
                    target.name,
                    src_dir_fd=directory_fd,
                    dst_dir_fd=directory_fd,
                    follow_symlinks=False,
                )
            except FileExistsError as exc:
                raise hold_type("owner authorization appeared during publication; refusing overwrite") from exc
            os.fsync(directory_fd)
            os.unlink(temp_name, dir_fd=directory_fd)
            temp_name = ""
            os.fsync(directory_fd)
            return True
        except hold_type:
            raise
        except OSError as exc:
            raise hold_type("cannot durably publish the verified owner authorization") from exc
        finally:
            if temp_name:
                try:
                    os.unlink(temp_name, dir_fd=directory_fd)
                except FileNotFoundError:
                    pass
                except OSError:
                    # A later locked publication validates and removes this
                    # private orphan before considering the final path.
                    pass
            os.close(fd)
    except hold_type:
        raise
    except OSError as exc:
        raise hold_type("cannot safely inspect or publish the owner authorization") from exc
    finally:
        if lock_fd is not None:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)
        os.close(directory_fd)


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
