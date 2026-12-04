#!/usr/bin/env python3
"""Encrypt, restore-test, and verify the Deathstar TPM owner-auth backup.

The credential is never written in plaintext to removable media or a temporary
file. Encryption uses GnuPG AES-256 with SHA-512 S2K and MDC integrity;
the passphrase is entered through the controlling terminal and never appears
in argv, the environment, or logs.
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import hmac
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from set_graph_checkpoint_tpm_owner_auth import (  # noqa: E402
    AUTH_BYTES,
    DEFAULT_AUTH_FILE,
    EXPECTED_HOSTNAME,
    CeremonyHold,
    _check_credential_directory,
    _check_host,
    _check_root,
    _env,
    read_physical_preflight,
    validate_deathstar_tpm_identity,
    validate_owner_auth_stat,
    verify_owner_auth_bytes_works,
)

MAGIC = b"ASSTX-TPM-OWNER-AUTH-GPG\x01"
GPG_S2K_COUNT = "65011712"
MIN_PASSPHRASE_CHARS = 20
MAX_PASSPHRASE_BYTES = 1024
ENCRYPTION_DESCRIPTION = "OpenPGP symmetric AES-256; SHA-512 S2K; MDC integrity"
BACKUP_FILENAME = "deathstar-owner-auth.gpg"
TPM_DEVICE = "/dev/tpmrm0"
BACKUP_CONFIRMATION = "ENCRYPT-OWNER-AUTH-TO-REMOVABLE-USB"
RESTORE_CONFIRMATION = "RESTORE-OWNER-AUTH-FROM-ENCRYPTED-BACKUP"


class BackupHold(RuntimeError):
    """The encrypted owner-auth backup must not proceed."""


def _run_capture(argv: list[str]) -> str:
    try:
        result = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            close_fds=True,
            env={"PATH": os.defpath, "LANG": "C", "LC_ALL": "C"},
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BackupHold("removable-media identity query failed") from exc
    if result.returncode != 0:
        raise BackupHold("removable-media identity query failed")
    return result.stdout.strip()


def _read_owner_auth() -> bytes:
    try:
        _check_credential_directory(create=False)
        path_info = DEFAULT_AUTH_FILE.lstat()
        fd = os.open(
            DEFAULT_AUTH_FILE, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW
        )
    except (CeremonyHold, OSError) as exc:
        raise BackupHold("root-only owner authorization file is unavailable or invalid") from exc
    try:
        info = os.fstat(fd)
        validate_owner_auth_stat(info)
        if (info.st_dev, info.st_ino) != (path_info.st_dev, path_info.st_ino):
            raise BackupHold("owner authorization path changed during secure open")
        value = os.read(fd, AUTH_BYTES + 1)
        if len(value) != AUTH_BYTES:
            raise BackupHold("owner authorization length changed during backup")
        return value
    except CeremonyHold as exc:
        raise BackupHold("root-only owner authorization file metadata is invalid") from exc
    finally:
        os.close(fd)


def validate_removable_directory(
    directory: Path, expected_serial: str, expected_uuid: str, *, create: bool
) -> dict:
    if not directory.is_absolute() or directory == Path("/"):
        raise BackupHold("backup directory must be an absolute path on removable media")
    if not expected_serial or not expected_uuid:
        raise BackupHold("expected USB serial and filesystem UUID are required")
    if directory.is_symlink():
        raise BackupHold("backup directory must not be a symlink")
    parent = directory.parent
    if not parent.is_dir() or parent.is_symlink():
        raise BackupHold("backup directory parent must already exist and must not be a symlink")
    try:
        resolved_parent = parent.resolve(strict=True)
    except OSError as exc:
        raise BackupHold("backup directory parent cannot be resolved") from exc
    if resolved_parent != parent:
        raise BackupHold("backup directory parent must use its canonical path")

    try:
        mount_json = json.loads(_run_capture([
            "findmnt", "--json", "--target", str(parent),
            "--output", "SOURCE,FSTYPE,OPTIONS,TARGET",
        ]))
        mounts = mount_json.get("filesystems", [])
        if len(mounts) != 1:
            raise BackupHold("backup destination does not resolve to exactly one mount")
        mount = mounts[0]
        source = mount["source"]
        fstype = mount["fstype"]
        options = mount["options"].split(",")
        target = Path(mount["target"])
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise BackupHold("backup destination mount metadata is malformed") from exc

    writable = "rw" in options and "ro" not in options
    readable = "ro" in options or writable
    if (not source.startswith("/dev/") or fstype != "ext4"
            or (create and not writable) or (not create and not readable)
            or target == Path("/")
            or not (parent == target or target in parent.parents)):
        requirement = "writable" if create else "readable"
        raise BackupHold(
            f"backup destination must be a {requirement} ext4 filesystem on a separate block device"
        )
    try:
        source_stat = os.stat(source)
    except OSError as exc:
        raise BackupHold("backup filesystem source is unavailable") from exc
    if not stat.S_ISBLK(source_stat.st_mode):
        raise BackupHold("backup filesystem source is not a block device")

    filesystem_uuid = _run_capture(["blkid", "-s", "UUID", "-o", "value", source])
    if filesystem_uuid != expected_uuid:
        raise BackupHold("backup filesystem UUID does not match the explicitly confirmed device")

    parent_device = _run_capture(["lsblk", "-ndo", "PKNAME", source])
    if not parent_device or "/" in parent_device:
        raise BackupHold("cannot identify the parent USB device")
    device_path = "/dev/" + parent_device
    properties = _run_capture(["udevadm", "info", "--query=property", "--name", device_path])
    parsed = {}
    for line in properties.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            parsed[key] = value
    if parsed.get("ID_BUS") != "usb" or parsed.get("ID_SERIAL") != expected_serial:
        raise BackupHold("backup device is not the explicitly confirmed USB device")

    try:
        mount_stat = os.stat(target)
        parent_stat = os.stat(parent)
    except OSError as exc:
        raise BackupHold("backup mountpoint is unavailable") from exc
    if mount_stat.st_dev != parent_stat.st_dev:
        raise BackupHold("backup directory is not on the identified filesystem")

    if directory.exists():
        info = directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_gid != 0
                or stat.S_IMODE(info.st_mode) != 0o700):
            raise BackupHold("existing backup directory must be root:root mode 0700")
    elif create:
        try:
            os.mkdir(directory, 0o700)
            os.chown(directory, 0, 0)
            created_info = directory.lstat()
            if (not stat.S_ISDIR(created_info.st_mode) or created_info.st_uid != 0
                    or created_info.st_gid != 0 or stat.S_IMODE(created_info.st_mode) != 0o700):
                raise BackupHold("created backup directory did not retain root-only custody")
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            parent_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)
            try:
                os.fsync(parent_fd)
            finally:
                os.close(parent_fd)
        except OSError as exc:
            raise BackupHold("cannot create a private backup directory on removable media") from exc
    else:
        raise BackupHold("encrypted owner-auth backup directory does not exist")

    return {
        "mount_source": source,
        "mount_target": str(target),
        "filesystem": fstype,
        "filesystem_uuid": filesystem_uuid,
        "device": device_path,
        "device_serial": parsed["ID_SERIAL"],
        "device_bus": parsed["ID_BUS"],
        "mount_read_write": writable,
    }


def _validate_passphrase(passphrase: str) -> bytes:
    if len(passphrase) < MIN_PASSPHRASE_CHARS:
        raise BackupHold(f"backup passphrase must contain at least {MIN_PASSPHRASE_CHARS} characters")
    if any(character in passphrase for character in ("\x00", "\n", "\r")):
        raise BackupHold("backup passphrase must not contain NUL or line breaks")
    try:
        encoded = passphrase.encode("utf-8", errors="strict")
    except UnicodeEncodeError as exc:
        raise BackupHold("backup passphrase is not valid UTF-8") from exc
    if len(encoded) > MAX_PASSPHRASE_BYTES:
        raise BackupHold(
            f"backup passphrase must not exceed {MAX_PASSPHRASE_BYTES} UTF-8 bytes"
        )
    return encoded


def _trusted_gpg() -> str:
    candidate = shutil.which("gpg", path=os.defpath)
    if not candidate:
        raise BackupHold("GnuPG is not installed")
    try:
        path = Path(candidate).resolve(strict=True)
        info = path.stat()
    except OSError as exc:
        raise BackupHold("GnuPG executable is unavailable") from exc
    if (not stat.S_ISREG(info.st_mode) or not os.access(path, os.X_OK)
            or info.st_uid != 0 or info.st_mode & 0o022):
        raise BackupHold("GnuPG executable is not root-controlled")
    return str(path)


def _gpg_transform(operation: str, data: bytes, passphrase: str) -> bytes:
    encoded = _validate_passphrase(passphrase)
    gpg = _trusted_gpg()
    read_fd, write_fd = os.pipe()
    try:
        try:
            view = memoryview(encoded + b"\n")
            while view:
                written = os.write(write_fd, view)
                if written <= 0:
                    raise BackupHold("cannot provide passphrase to GnuPG securely")
                view = view[written:]
        finally:
            os.close(write_fd)

        with tempfile.TemporaryDirectory(
            prefix="assistx-owner-auth-gpg-", dir="/tmp"
        ) as home:
            os.chmod(home, 0o700)
            args = [
                gpg, "--homedir", home, "--no-options", "--no-autostart",
                "--no-symkey-cache", "--batch", "--quiet", "--no-tty",
                "--pinentry-mode", "loopback", "--passphrase-fd", str(read_fd),
                "--output", "-",
            ]
            if operation == "encrypt":
                args.extend([
                    "--symmetric", "--cipher-algo", "AES256",
                    "--s2k-mode", "3", "--s2k-digest-algo", "SHA512",
                    "--s2k-count", GPG_S2K_COUNT,
                    "--compress-algo", "none", "--force-mdc",
                ])
            elif operation == "decrypt":
                args.append("--decrypt")
            else:
                raise BackupHold("unsupported encrypted-backup operation")
            try:
                result = subprocess.run(
                    args,
                    input=data,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=60,
                    check=False,
                    close_fds=True,
                    pass_fds=(read_fd,),
                    env={"PATH": os.defpath, "LANG": "C", "LC_ALL": "C"},
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise BackupHold("GnuPG encryption/decryption failed") from exc
            if result.returncode != 0:
                raise BackupHold("backup authentication failed; passphrase or encrypted data is incorrect")
            if not result.stdout:
                raise BackupHold("GnuPG produced an empty encrypted/decrypted result")
            return result.stdout
    finally:
        os.close(read_fd)


def encrypt_credential(secret: bytes, passphrase: str) -> bytes:
    if len(secret) != AUTH_BYTES:
        raise BackupHold("owner authorization must be exactly 32 bytes")
    return MAGIC + _gpg_transform("encrypt", secret, passphrase)


def decrypt_credential(blob: bytes, passphrase: str) -> bytes:
    if not blob.startswith(MAGIC) or len(blob) <= len(MAGIC) + 32:
        raise BackupHold("encrypted owner-auth backup has an unsupported format or length")
    plaintext = _gpg_transform("decrypt", blob[len(MAGIC):], passphrase)
    if len(plaintext) != AUTH_BYTES:
        raise BackupHold("decrypted owner authorization has an invalid length")
    return plaintext


def _read_backup_file(path: Path) -> bytes:
    if not path.is_absolute() or path.is_symlink():
        raise BackupHold("encrypted backup path must be absolute and symlink-free")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    except OSError as exc:
        raise BackupHold("encrypted backup file cannot be opened safely") from exc
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_gid != 0
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1
                or info.st_size > 4096):
            raise BackupHold("encrypted backup file must be root:root mode 0600 and single-link")
        data = os.read(fd, 4097)
        if len(data) != info.st_size:
            raise BackupHold("encrypted backup changed while being read")
        return data
    finally:
        os.close(fd)


def _write_backup_file(path: Path, blob: bytes) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError as exc:
        raise BackupHold("encrypted backup already exists; refusing overwrite") from exc
    except OSError as exc:
        raise BackupHold("cannot create encrypted backup file safely") from exc
    complete = False
    try:
        os.fchown(fd, 0, 0)
        os.fchmod(fd, 0o600)
        view = memoryview(blob)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise BackupHold("short write creating encrypted backup")
            view = view[written:]
        os.fsync(fd)
        complete = True
    finally:
        os.close(fd)
        if not complete:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
    parent_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        os.fsync(parent_fd)
    finally:
        os.close(parent_fd)


def _prompt_passphrase(*, confirm: bool) -> str:
    try:
        with open("/dev/tty", "r+", encoding="utf-8") as tty:
            first = getpass.getpass("Offline owner-auth backup passphrase: ", stream=tty)
            if confirm:
                second = getpass.getpass("Repeat backup passphrase: ", stream=tty)
                if not hmac.compare_digest(first, second):
                    raise BackupHold("backup passphrases did not match")
        _validate_passphrase(first)
        return first
    except (EOFError, OSError) as exc:
        raise BackupHold("a controlling terminal is required for passphrase entry") from exc


def backup_owner_auth(
    directory: Path, expected_serial: str, expected_uuid: str, passphrase: str
) -> dict:
    _check_root()
    _check_host()
    media = validate_removable_directory(
        directory, expected_serial, expected_uuid, create=True
    )
    secret = _read_owner_auth()
    destination = directory / BACKUP_FILENAME
    blob = encrypt_credential(secret, passphrase)
    _write_backup_file(destination, blob)

    # Restore-test from the bytes read back off the removable filesystem. The
    # plaintext exists only in memory and is compared without logging it.
    restored_blob = _read_backup_file(destination)
    restored_secret = decrypt_credential(restored_blob, passphrase)
    if not hmac.compare_digest(secret, restored_secret):
        raise BackupHold("encrypted backup restore-test did not match the source credential")
    return {
        "action": "backup-owner-auth",
        "status": "PASS",
        "host": EXPECTED_HOSTNAME,
        "backup_path": str(destination),
        "backup_bytes": len(restored_blob),
        "backup_sha256": hashlib.sha256(restored_blob).hexdigest(),
        "credential_bytes": AUTH_BYTES,
        "encryption": ENCRYPTION_DESCRIPTION,
        "restore_test": "PASS",
        "credential_matches_source": True,
        "secret_contents_recorded": False,
        "media": media,
    }


def verify_owner_auth_backup(
    backup_file: Path, expected_serial: str, expected_uuid: str, passphrase: str
) -> dict:
    if backup_file.name != BACKUP_FILENAME:
        raise BackupHold("encrypted backup filename does not match the supported format")
    _check_root()
    _check_host()
    media = validate_removable_directory(
        backup_file.parent, expected_serial, expected_uuid, create=False
    )
    secret = _read_owner_auth()
    blob = _read_backup_file(backup_file)
    restored_secret = decrypt_credential(blob, passphrase)
    if not hmac.compare_digest(secret, restored_secret):
        raise BackupHold("restored credential does not match the root-only source credential")
    return {
        "action": "verify-owner-auth-backup",
        "status": "PASS",
        "host": EXPECTED_HOSTNAME,
        "backup_path": str(backup_file),
        "backup_bytes": len(blob),
        "backup_sha256": hashlib.sha256(blob).hexdigest(),
        "credential_bytes": AUTH_BYTES,
        "restore_test": "PASS",
        "credential_matches_source": True,
        "secret_contents_recorded": False,
        "media": media,
    }


def _write_owner_auth_file(secret: bytes) -> None:
    if len(secret) != AUTH_BYTES:
        raise BackupHold("restored owner authorization must be exactly 32 bytes")
    try:
        _check_credential_directory(create=True)
    except CeremonyHold as exc:
        raise BackupHold("cannot establish the root-only owner authorization directory") from exc
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW
    try:
        fd = os.open(DEFAULT_AUTH_FILE, flags, 0o600)
    except FileExistsError as exc:
        raise BackupHold("owner authorization file already exists; refusing overwrite") from exc
    except OSError as exc:
        raise BackupHold("cannot restore owner authorization file safely") from exc
    complete = False
    try:
        os.fchown(fd, 0, 0)
        os.fchmod(fd, 0o600)
        view = memoryview(secret)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise BackupHold("short write restoring owner authorization file")
            view = view[written:]
        os.fsync(fd)
        complete = True
    finally:
        os.close(fd)
        if not complete:
            try:
                DEFAULT_AUTH_FILE.unlink()
            except FileNotFoundError:
                pass
    parent_fd = os.open(
        DEFAULT_AUTH_FILE.parent,
        os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW,
    )
    try:
        os.fsync(parent_fd)
    finally:
        os.close(parent_fd)


def restore_owner_auth_backup(
    backup_file: Path, expected_serial: str, expected_uuid: str, passphrase: str
) -> dict:
    if backup_file.name != BACKUP_FILENAME:
        raise BackupHold("encrypted backup filename does not match the supported format")
    _check_root()
    _check_host()
    media = validate_removable_directory(
        backup_file.parent, expected_serial, expected_uuid, create=False
    )
    blob = _read_backup_file(backup_file)
    secret = decrypt_credential(blob, passphrase)

    file_created = not DEFAULT_AUTH_FILE.exists()
    if not file_created:
        existing = _read_owner_auth()
        if not hmac.compare_digest(secret, existing):
            raise BackupHold("owner authorization file already exists; refusing overwrite because contents differ")

    try:
        preflight = read_physical_preflight(TPM_DEVICE)
        hierarchy = validate_deathstar_tpm_identity(preflight)
    except CeremonyHold as exc:
        raise BackupHold("qualified Deathstar TPM preflight failed; owner authorization was not restored") from exc
    if not hierarchy["owner_auth_set"]:
        raise BackupHold("ownerAuthSet is unset; this restore path is reserved for post-ceremony credential recovery")

    try:
        verify_owner_auth_bytes_works(secret, _env(TPM_DEVICE))
    except CeremonyHold as exc:
        raise BackupHold(
            "decrypted credential was not proven against the Deathstar TPM; "
            "no owner authorization file was created or overwritten"
        ) from exc

    if file_created:
        _write_owner_auth_file(secret)
    restored = _read_owner_auth()
    if not hmac.compare_digest(secret, restored):
        raise BackupHold("restored owner authorization failed its in-memory readback check")
    return {
        "action": "restore-owner-auth-backup",
        "status": "PASS",
        "host": EXPECTED_HOSTNAME,
        "credential_path": str(DEFAULT_AUTH_FILE),
        "backup_path": str(backup_file),
        "backup_sha256": hashlib.sha256(blob).hexdigest(),
        "credential_bytes": AUTH_BYTES,
        "credential_owner": "root:root",
        "credential_mode": "0600",
        "credential_file_created": file_created,
        "owner_auth_set": True,
        "tpm_authentication": "PASS",
        "restore_test": "PASS",
        "secret_contents_recorded": False,
        "media": media,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    backup = subparsers.add_parser("backup", help="create an encrypted removable-media backup")
    backup.add_argument("--directory", type=Path, required=True)
    backup.add_argument("--expected-device-serial", required=True)
    backup.add_argument("--expected-filesystem-uuid", required=True)
    backup.add_argument("--confirm-removable-backup", required=True)

    verify = subparsers.add_parser("verify", help="restore-test an existing encrypted backup")
    verify.add_argument("--backup-file", type=Path, required=True)
    verify.add_argument("--expected-device-serial", required=True)
    verify.add_argument("--expected-filesystem-uuid", required=True)

    restore = subparsers.add_parser("restore", help="restore a missing owner-auth file from encrypted removable media")
    restore.add_argument("--backup-file", type=Path, required=True)
    restore.add_argument("--expected-device-serial", required=True)
    restore.add_argument("--expected-filesystem-uuid", required=True)
    restore.add_argument("--confirm-restore-owner-auth", required=True)

    args = parser.parse_args(argv)
    try:
        _check_root()
        _check_host()
        if args.command == "backup":
            if args.confirm_removable_backup != BACKUP_CONFIRMATION:
                raise BackupHold("explicit removable-media backup confirmation did not match")
            passphrase = _prompt_passphrase(confirm=True)
            report = backup_owner_auth(
                args.directory, args.expected_device_serial,
                args.expected_filesystem_uuid, passphrase,
            )
        elif args.command == "verify":
            passphrase = _prompt_passphrase(confirm=False)
            report = verify_owner_auth_backup(
                args.backup_file, args.expected_device_serial,
                args.expected_filesystem_uuid, passphrase,
            )
        else:
            if args.confirm_restore_owner_auth != RESTORE_CONFIRMATION:
                raise BackupHold("explicit owner-auth restore confirmation did not match")
            passphrase = _prompt_passphrase(confirm=False)
            report = restore_owner_auth_backup(
                args.backup_file, args.expected_device_serial,
                args.expected_filesystem_uuid, passphrase,
            )
    except (BackupHold, CeremonyHold) as exc:
        print(json.dumps({"status": "HOLD", "reason": str(exc)}, sort_keys=True))
        return 2
    print(json.dumps(report, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
