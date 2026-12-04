#!/usr/bin/env python3
"""Encrypt, restore-test, and verify the Deathstar TPM owner-auth backup.

The credential is never written in plaintext to removable media. Restore
publication uses a short-lived 0600 staging file inside the root-only
credential directory; it is fsynced and atomically linked into place before
the staging name is removed. Encryption uses GnuPG AES-256 with SHA-512 S2K and MDC integrity;
the passphrase is entered through the controlling terminal and never appears
in argv, the environment, or logs.
"""
from __future__ import annotations

import argparse
import fcntl
import getpass
import hashlib
import hmac
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "src"))

from set_graph_checkpoint_tpm_owner_auth import (  # noqa: E402
    AUTH_BYTES,
    DEFAULT_AUTH_FILE,
    EXPECTED_HOSTNAME,
    OWNER_AUTH_LOCK_FILENAME,
    OWNER_AUTH_TEMP_PREFIX,
    CeremonyHold,
    _check_credential_directory,
    _check_host,
    _check_root,
    _env,
    _open_owner_auth_lock,
    _publish_owner_auth_file,
    read_physical_preflight,
    validate_deathstar_tpm_identity,
    validate_owner_auth_stat,
    verify_owner_auth_bytes_works,
)

from assistx.owner_auth_backup_witness import (  # noqa: E402
    OwnerAuthBackupWitnessHold,
    build_identity_sha256,
    load_owner_auth_backup_witness,
)

MAGIC = b"ASSTX-TPM-OWNER-AUTH-GPG\x01"
GPG_S2K_COUNT = "65011712"
MIN_PASSPHRASE_CHARS = 20
MAX_PASSPHRASE_BYTES = 1024
ENCRYPTION_DESCRIPTION = "OpenPGP symmetric AES-256; SHA-512 S2K; MDC integrity"
BACKUP_FILENAME = "deathstar-owner-auth.gpg"
TPM_DEVICE = "/dev/tpmrm0"
RESTORE_LOCK_FILENAME = OWNER_AUTH_LOCK_FILENAME
RESTORE_TEMP_PREFIX = OWNER_AUTH_TEMP_PREFIX
BACKUP_CONFIRMATION = "ENCRYPT-OWNER-AUTH-TO-REMOVABLE-USB"
RESTORE_CONFIRMATION = "RESTORE-OWNER-AUTH-FROM-ENCRYPTED-BACKUP"
WITNESS_ANCHOR_CONFIRMATION = "ANCHOR-OWNER-AUTH-BACKUP-GENERATION"
DEFAULT_WITNESS_SCOPE = "owner-auth-backup-deathstar"
DEFAULT_WITNESS_EPOCH = 1
BACKUP_GENERATION_SCHEMA = "assistx.owner-auth-backup-generation.v1"
BACKUP_GENERATION_PREFIX = ".owner.auth.backup-generation."
BACKUP_GENERATION_TEMP_PREFIX = ".owner.auth.backup-publish."
BACKUP_ARTIFACT_TEMP_PREFIX = ".owner.auth.backup-artifact."
BACKUP_ARTIFACT_MAX_BYTES = 4096
BACKUP_GENERATION_ZERO = "0" * 64
BACKUP_GENERATION_MAX_BYTES = 4096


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
        if not stat.S_ISREG(path_info.st_mode):
            raise BackupHold("owner authorization path is not a regular file")
        fd = os.open(
            DEFAULT_AUTH_FILE,
            os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK,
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
        mount_probe = directory if directory.exists() else parent
        mount_json = json.loads(_run_capture([
            "findmnt", "--json", "--target", str(mount_probe),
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
            or not (mount_probe == target or target in mount_probe.parents)):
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
        directory_stat = os.stat(directory) if directory.exists() else None
    except OSError as exc:
        raise BackupHold("backup mountpoint is unavailable") from exc
    if mount_stat.st_dev != parent_stat.st_dev:
        raise BackupHold("backup directory parent is not on the identified filesystem")
    if directory_stat is not None and directory_stat.st_dev != parent_stat.st_dev:
        raise BackupHold("backup directory is a nested mount on a different filesystem")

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
            if os.stat(directory).st_dev != parent_stat.st_dev:
                raise BackupHold("created backup directory is not on the confirmed removable filesystem")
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
                    capture_output=True,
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


def _read_backup_file(path: Path, *, directory_fd: int | None = None) -> bytes:
    if not path.is_absolute() or (directory_fd is None and path.is_symlink()):
        raise BackupHold("encrypted backup path must be absolute and symlink-free")
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        if directory_fd is None:
            path_info = path.lstat()
            if not stat.S_ISREG(path_info.st_mode):
                raise BackupHold("encrypted backup file must be a regular file")
            fd = os.open(path, flags)
        else:
            path_info = os.stat(path.name, dir_fd=directory_fd, follow_symlinks=False)
            if not stat.S_ISREG(path_info.st_mode):
                raise BackupHold("encrypted backup file must be a regular file")
            fd = os.open(path.name, flags, dir_fd=directory_fd)
    except BackupHold:
        raise
    except OSError as exc:
        raise BackupHold("encrypted backup file cannot be opened safely") from exc
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_gid != 0
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1
                or info.st_size > BACKUP_ARTIFACT_MAX_BYTES):
            raise BackupHold("encrypted backup file must be root:root mode 0600 and single-link")
        if (info.st_dev, info.st_ino) != (path_info.st_dev, path_info.st_ino):
            raise BackupHold("encrypted backup path changed during secure open")
        data = os.read(fd, BACKUP_ARTIFACT_MAX_BYTES + 1)
        if len(data) != info.st_size:
            raise BackupHold("encrypted backup changed while being read")
        return data
    finally:
        os.close(fd)


def _mount_id_for_fd(fd: int) -> int:
    """Return the Linux mount ID for an open descriptor; fail closed if unavailable."""
    try:
        content = Path(f"/proc/self/fdinfo/{fd}").read_text(encoding="ascii")
    except OSError as exc:
        raise BackupHold("cannot inspect pinned backup mount identity") from exc
    matches = re.findall(r"^mnt_id:\s*([0-9]+)\s*$", content, flags=re.MULTILINE)
    if len(matches) != 1:
        raise BackupHold("pinned backup descriptor has no unique Linux mount ID")
    return int(matches[0])


def _verify_backup_directory_binding(directory: Path, directory_fd: int) -> int:
    """Prove the pathname still resolves to the exact pinned directory mount."""
    try:
        current_fd = os.open(
            directory,
            os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW,
        )
    except OSError as exc:
        raise BackupHold("backup directory path changed while validating removable media") from exc
    try:
        pinned = os.fstat(directory_fd)
        current = os.fstat(current_fd)
        pinned_mount_id = _mount_id_for_fd(directory_fd)
        current_mount_id = _mount_id_for_fd(current_fd)
        if (
            not stat.S_ISDIR(pinned.st_mode)
            or not stat.S_ISDIR(current.st_mode)
            or (current.st_dev, current.st_ino) != (pinned.st_dev, pinned.st_ino)
            or current_mount_id != pinned_mount_id
        ):
            raise BackupHold("backup directory mount identity changed during validation")
        return pinned_mount_id
    finally:
        os.close(current_fd)


def _open_backup_media_directory(
    directory: Path,
    expected_serial: str,
    expected_uuid: str,
    *,
    expected_media: dict | None = None,
) -> tuple[int, dict]:
    """Open and validate one removable-media directory before any file write."""
    try:
        directory_fd = os.open(
            directory,
            os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW,
        )
    except OSError as exc:
        raise BackupHold("backup directory cannot be pinned for media validation") from exc
    try:
        pinned = os.fstat(directory_fd)
        if not stat.S_ISDIR(pinned.st_mode):
            raise BackupHold("backup directory is not a directory")
        current_media = validate_removable_directory(
            directory, expected_serial, expected_uuid, create=False
        )
        mount_id = _verify_backup_directory_binding(directory, directory_fd)
        current_media = {**current_media, "mount_id": mount_id}
        if expected_media is not None and any(
            current_media.get(key) != value for key, value in expected_media.items()
        ):
            raise BackupHold("removable backup media identity changed during the operation")
        return directory_fd, current_media
    except BaseException:
        os.close(directory_fd)
        raise


def _revalidate_backup_media_and_read(
    backup_file: Path,
    expected_serial: str,
    expected_uuid: str,
    *,
    expected_media: dict | None = None,
    directory_fd: int | None = None,
) -> tuple[dict, bytes]:
    """Pin the backup directory while rechecking USB identity and ciphertext."""
    owns_directory_fd = directory_fd is None
    if directory_fd is None:
        directory_fd, current_media = _open_backup_media_directory(
            backup_file.parent,
            expected_serial,
            expected_uuid,
            expected_media=expected_media,
        )
    else:
        current_media = validate_removable_directory(
            backup_file.parent, expected_serial, expected_uuid, create=False
        )
        mount_id = _verify_backup_directory_binding(
            backup_file.parent, directory_fd
        )
        current_media = {**current_media, "mount_id": mount_id}
        if expected_media is not None and any(
            current_media.get(key) != value for key, value in expected_media.items()
        ):
            raise BackupHold("removable backup media identity changed during the operation")

    try:
        blob = _read_backup_file(backup_file, directory_fd=directory_fd)

        # Recheck after the openat read. If the mountpoint was replaced while
        # reading, the descriptor still references the original directory but
        # the pathname now resolves elsewhere; do not accept that split view.
        after_media = validate_removable_directory(
            backup_file.parent, expected_serial, expected_uuid, create=False
        )
        after_mount_id = _verify_backup_directory_binding(
            backup_file.parent, directory_fd
        )
        after_media = {**after_media, "mount_id": after_mount_id}
        if after_media != current_media:
            raise BackupHold("removable backup media changed while reading the backup")
        return current_media, blob
    finally:
        if owns_directory_fd:
            os.close(directory_fd)


def _cleanup_backup_artifact_temps(directory_fd: int) -> None:
    """Reconcile only private staging entries left by an interrupted publish.

    A single-link stage is an uncommitted artifact and is discarded. A
    two-link stage is accepted only when its other link is the exact final
    backup inode; that is the recoverable post-link/pre-cleanup state.
    Anything ambiguous is a hard HOLD.
    """
    removed = False
    names = os.listdir(directory_fd)
    for name in names:
        if not name.startswith(BACKUP_ARTIFACT_TEMP_PREFIX):
            continue
        suffix = name[len(BACKUP_ARTIFACT_TEMP_PREFIX) :]
        if not re.fullmatch(r"[0-9a-f]{32}", suffix):
            raise BackupHold("stale encrypted-backup staging entry has an invalid name")
        try:
            fd = os.open(
                name,
                os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=directory_fd,
            )
        except OSError as exc:
            raise BackupHold("stale encrypted-backup staging entry cannot be opened safely") from exc
        final_fd = None
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != 0
                or info.st_gid != 0
                or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_nlink not in (1, 2)
                or info.st_size < 0
                or info.st_size > BACKUP_ARTIFACT_MAX_BYTES
            ):
                raise BackupHold("stale encrypted-backup staging entry has unsafe metadata")
            staged = os.pread(fd, info.st_size + 1, 0)
            if len(staged) != info.st_size:
                raise BackupHold("stale encrypted-backup staging entry changed while being read")

            try:
                final_fd = os.open(
                    BACKUP_FILENAME,
                    os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK,
                    dir_fd=directory_fd,
                )
            except FileNotFoundError:
                final_info = None
            except OSError as exc:
                raise BackupHold("existing encrypted backup cannot be inspected safely") from exc
            else:
                final_info = os.fstat(final_fd)
                if (
                    not stat.S_ISREG(final_info.st_mode)
                    or final_info.st_uid != 0
                    or final_info.st_gid != 0
                    or stat.S_IMODE(final_info.st_mode) != 0o600
                    or final_info.st_size < 0
                    or final_info.st_size > BACKUP_ARTIFACT_MAX_BYTES
                    or final_info.st_nlink not in (1, 2)
                ):
                    raise BackupHold("existing encrypted backup has unsafe metadata")

            same_inode = final_info is not None and (final_info.st_dev, final_info.st_ino) == (info.st_dev, info.st_ino)
            if info.st_nlink == 2:
                if (
                    not same_inode
                    or final_info.st_nlink != 2
                    or not staged.startswith(MAGIC)
                    or len(staged) <= len(MAGIC) + 32
                ):
                    raise BackupHold("stale encrypted-backup staging entry has an unexpected hard-link state")
            elif same_inode or (final_info is not None and final_info.st_nlink != 1):
                raise BackupHold("stale encrypted-backup staging entry conflicts with the final artifact")
        finally:
            if final_fd is not None:
                os.close(final_fd)
            os.close(fd)

        try:
            os.unlink(name, dir_fd=directory_fd)
        except OSError as exc:
            raise BackupHold("cannot remove stale encrypted-backup staging entry") from exc
        removed = True

    if removed:
        try:
            os.fsync(directory_fd)
        except OSError as exc:
            raise BackupHold("cannot durably clean encrypted-backup staging entries") from exc


def _write_backup_file(path: Path, blob: bytes, *, directory_fd: int | None = None) -> None:
    """Atomically publish one encrypted artifact without replacing an existing one."""
    if not path.is_absolute() or path.name in ("", ".", "..") or path.parent.is_symlink():
        raise BackupHold("encrypted backup path must be absolute and symlink-free")
    try:
        if path.parent.resolve(strict=True) != path.parent:
            raise BackupHold("encrypted backup parent must use its canonical path")
    except OSError as exc:
        raise BackupHold("encrypted backup parent cannot be resolved") from exc

    owns_directory_fd = directory_fd is None
    if directory_fd is None:
        try:
            directory_fd = os.open(
                path.parent,
                os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW,
            )
        except OSError as exc:
            raise BackupHold("encrypted backup directory cannot be opened safely") from exc

    fd = None
    temp_name = BACKUP_ARTIFACT_TEMP_PREFIX + os.urandom(16).hex()
    published = False
    locked = False
    try:
        directory_info = os.fstat(directory_fd)
        if not stat.S_ISDIR(directory_info.st_mode):
            raise BackupHold("encrypted backup parent is not a directory")
        try:
            fcntl.flock(directory_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except BlockingIOError as exc:
            raise BackupHold("another encrypted-backup publication is already in progress") from exc
        except OSError as exc:
            raise BackupHold("cannot acquire encrypted-backup publication lock") from exc
        if owns_directory_fd:
            try:
                current_parent = os.stat(path.parent, follow_symlinks=False)
            except OSError as exc:
                raise BackupHold("encrypted backup parent changed before publication") from exc
            if not stat.S_ISDIR(current_parent.st_mode) or (current_parent.st_dev, current_parent.st_ino) != (
                directory_info.st_dev,
                directory_info.st_ino,
            ):
                raise BackupHold("encrypted backup parent changed before publication")

        _cleanup_backup_artifact_temps(directory_fd)
        try:
            fd = os.open(
                temp_name,
                os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW,
                0o600,
                dir_fd=directory_fd,
            )
        except OSError as exc:
            raise BackupHold("cannot create private encrypted-backup staging file") from exc
        try:
            os.fchown(fd, 0, 0)
            os.fchmod(fd, 0o600)
            view = memoryview(blob)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise BackupHold("short write staging encrypted backup")
                view = view[written:]
            os.fsync(fd)
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != 0
                or info.st_gid != 0
                or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_nlink != 1
                or info.st_size != len(blob)
                or info.st_size > BACKUP_ARTIFACT_MAX_BYTES
                or os.pread(fd, len(blob) + 1, 0) != blob
            ):
                raise BackupHold("staged encrypted backup failed custody or readback validation")
        except BackupHold:
            raise
        except OSError as exc:
            raise BackupHold("cannot durably write encrypted-backup staging file") from exc

        try:
            os.link(
                temp_name,
                path.name,
                src_dir_fd=directory_fd,
                dst_dir_fd=directory_fd,
                follow_symlinks=False,
            )
        except FileExistsError as exc:
            raise BackupHold("encrypted backup already exists; refusing overwrite") from exc
        except OSError as exc:
            raise BackupHold("cannot atomically publish encrypted backup") from exc
        published = True

        # If this fsync fails, preserve both names. The next invocation can
        # prove they are the same complete inode and remove only the stage link.
        try:
            os.fsync(directory_fd)
            os.unlink(temp_name, dir_fd=directory_fd)
            temp_name = ""
            os.fsync(directory_fd)
        except OSError as exc:
            raise BackupHold("cannot durably publish encrypted backup directory entry") from exc

        readback = _read_backup_file(path, directory_fd=directory_fd)
        if not hmac.compare_digest(readback, blob):
            raise BackupHold("published encrypted backup failed exact readback validation")
    finally:
        try:
            if fd is not None:
                os.close(fd)
        finally:
            try:
                if temp_name and not published:
                    try:
                        os.unlink(temp_name, dir_fd=directory_fd)
                    except FileNotFoundError:
                        pass
                    except OSError as exc:
                        raise BackupHold("cannot clean incomplete encrypted-backup staging file") from exc
                    else:
                        try:
                            os.fsync(directory_fd)
                        except OSError as exc:
                            raise BackupHold("cannot durably clean incomplete encrypted-backup staging file") from exc
            finally:
                try:
                    if locked:
                        try:
                            fcntl.flock(directory_fd, fcntl.LOCK_UN)
                        except OSError as exc:
                            raise BackupHold("cannot release encrypted-backup publication lock") from exc
                finally:
                    if owns_directory_fd:
                        os.close(directory_fd)


def _canonical_generation_json(value: dict) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("ascii")


def _unique_generation_json(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise BackupHold("backup-generation record contains duplicate JSON keys")
        result[key] = value
    return result


def _open_backup_generation_lock() -> tuple[int, int]:
    try:
        _check_credential_directory(create=False)
        directory_fd = os.open(
            DEFAULT_AUTH_FILE.parent,
            os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW,
        )
    except (CeremonyHold, OSError) as exc:
        raise BackupHold("root-only owner-auth directory is unavailable for generation evidence") from exc
    try:
        lock_fd = _open_owner_auth_lock(directory_fd, BackupHold)
        return directory_fd, lock_fd
    except BaseException:
        os.close(directory_fd)
        raise


def _close_backup_generation_lock(directory_fd: int, lock_fd: int) -> None:
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        os.close(lock_fd)
        os.close(directory_fd)


def _read_generation_record_bytes(fd: int, size: int) -> bytes:
    chunks = []
    remaining = size + 1
    while remaining:
        chunk = os.read(fd, remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    data = b"".join(chunks)
    if len(data) != size:
        raise BackupHold("backup-generation record changed while being read")
    return data


def _cleanup_backup_generation_temps(directory_fd: int) -> None:
    removed = False
    names = os.listdir(directory_fd)
    for name in names:
        if not name.startswith(BACKUP_GENERATION_TEMP_PREFIX):
            continue
        suffix = name[len(BACKUP_GENERATION_TEMP_PREFIX):]
        if not re.fullmatch(r"[0-9a-f]{32}", suffix):
            raise BackupHold("stale backup-generation staging entry has an invalid name")
        try:
            fd = os.open(
                name,
                os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=directory_fd,
            )
        except OSError as exc:
            raise BackupHold("stale backup-generation staging entry cannot be opened safely") from exc
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != 0
                or info.st_gid != 0
                or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_nlink not in (1, 2)
                or info.st_size > BACKUP_GENERATION_MAX_BYTES
            ):
                raise BackupHold("stale backup-generation staging entry has unsafe metadata")
            published = False
            if info.st_nlink == 2:
                for candidate in names:
                    if not candidate.startswith(BACKUP_GENERATION_PREFIX):
                        continue
                    try:
                        target_info = os.stat(
                            candidate, dir_fd=directory_fd, follow_symlinks=False
                        )
                    except OSError:
                        continue
                    if (
                        target_info.st_dev == info.st_dev
                        and target_info.st_ino == info.st_ino
                    ):
                        published = True
                        break
            if (info.st_nlink == 2 and not published) or (
                info.st_nlink == 1 and published
            ):
                raise BackupHold("stale backup-generation staging entry has unexpected hard links")
        finally:
            os.close(fd)
        try:
            os.unlink(name, dir_fd=directory_fd)
        except OSError as exc:
            raise BackupHold("cannot remove stale backup-generation staging entry") from exc
        removed = True
    if removed:
        try:
            os.fsync(directory_fd)
        except OSError as exc:
            raise BackupHold("cannot durably clean backup-generation staging entries") from exc


def _read_backup_generation_records(directory_fd: int) -> list[dict]:
    candidates = []
    for name in os.listdir(directory_fd):
        if not name.startswith(BACKUP_GENERATION_PREFIX):
            continue
        match = re.fullmatch(
            re.escape(BACKUP_GENERATION_PREFIX) + r"([0-9]{20})\.json", name
        )
        if match is None:
            raise BackupHold("backup-generation journal contains an invalid record name")
        generation = int(match.group(1))
        if generation < 1:
            raise BackupHold("backup-generation journal contains an invalid generation")
        candidates.append((generation, name))
    candidates.sort()

    records = []
    previous_digest = BACKUP_GENERATION_ZERO
    expected_keys = {
        "schema", "host", "generation", "backup_filename", "backup_sha256",
        "previous_record_sha256", "media_serial", "filesystem_uuid", "record_sha256",
    }
    for expected_generation, (generation, name) in enumerate(candidates, start=1):
        if generation != expected_generation:
            raise BackupHold("backup-generation journal is not a contiguous monotonic sequence")
        try:
            fd = os.open(
                name,
                os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=directory_fd,
            )
        except OSError as exc:
            raise BackupHold("backup-generation record cannot be opened safely") from exc
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != 0
                or info.st_gid != 0
                or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_nlink != 1
                or info.st_size < 1
                or info.st_size > BACKUP_GENERATION_MAX_BYTES
            ):
                raise BackupHold("backup-generation record metadata is invalid")
            raw = _read_generation_record_bytes(fd, info.st_size)
        finally:
            os.close(fd)
        try:
            record = json.loads(
                raw.decode("ascii"), object_pairs_hook=_unique_generation_json
            )
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise BackupHold("backup-generation record is not valid canonical JSON") from exc
        if not isinstance(record, dict) or set(record) != expected_keys:
            raise BackupHold("backup-generation record schema is invalid")
        if raw != _canonical_generation_json(record):
            raise BackupHold("backup-generation record is not canonically encoded")
        if (
            record["schema"] != BACKUP_GENERATION_SCHEMA
            or record["host"] != EXPECTED_HOSTNAME
            or type(record["generation"]) is not int
            or record["generation"] != generation
            or record["backup_filename"] != BACKUP_FILENAME
            or not isinstance(record["media_serial"], str)
            or not record["media_serial"]
            or not isinstance(record["filesystem_uuid"], str)
            or not record["filesystem_uuid"]
            or not isinstance(record["backup_sha256"], str)
            or re.fullmatch(r"[0-9a-f]{64}", record["backup_sha256"]) is None
            or not isinstance(record["previous_record_sha256"], str)
            or re.fullmatch(r"[0-9a-f]{64}", record["previous_record_sha256"]) is None
            or not isinstance(record["record_sha256"], str)
            or re.fullmatch(r"[0-9a-f]{64}", record["record_sha256"]) is None
        ):
            raise BackupHold("backup-generation record fields are invalid")
        if not hmac.compare_digest(record["previous_record_sha256"], previous_digest):
            raise BackupHold("backup-generation hash chain does not match its predecessor")
        body = {key: value for key, value in record.items() if key != "record_sha256"}
        calculated = hashlib.sha256(_canonical_generation_json(body)).hexdigest()
        if not hmac.compare_digest(record["record_sha256"], calculated):
            raise BackupHold("backup-generation record digest is invalid")
        previous_digest = record["record_sha256"]
        records.append(record)
    return records


def _publish_backup_generation_record(directory_fd: int, record: dict) -> None:
    record_bytes = _canonical_generation_json(record)
    final_name = f"{BACKUP_GENERATION_PREFIX}{record['generation']:020d}.json"
    temp_name = BACKUP_GENERATION_TEMP_PREFIX + os.urandom(16).hex()
    fd = None
    try:
        try:
            fd = os.open(
                temp_name,
                os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW,
                0o600,
                dir_fd=directory_fd,
            )
        except OSError as exc:
            raise BackupHold("cannot create private backup-generation staging record") from exc
        os.fchown(fd, 0, 0)
        os.fchmod(fd, 0o600)
        view = memoryview(record_bytes)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise BackupHold("short write staging backup-generation record")
            view = view[written:]
        os.fsync(fd)
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != 0
            or info.st_gid != 0
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_nlink != 1
            or info.st_size != len(record_bytes)
            or os.pread(fd, len(record_bytes) + 1, 0) != record_bytes
        ):
            raise BackupHold("staged backup-generation record failed custody or readback validation")
        try:
            os.link(
                temp_name,
                final_name,
                src_dir_fd=directory_fd,
                dst_dir_fd=directory_fd,
                follow_symlinks=False,
            )
        except FileExistsError as exc:
            raise BackupHold("backup-generation record already exists; refusing replacement") from exc
        os.fsync(directory_fd)
        os.unlink(temp_name, dir_fd=directory_fd)
        temp_name = ""
        os.fsync(directory_fd)
    except BackupHold:
        raise
    except OSError as exc:
        raise BackupHold("cannot durably publish backup-generation evidence") from exc
    finally:
        if temp_name:
            try:
                os.unlink(temp_name, dir_fd=directory_fd)
            except OSError:
                pass
        if fd is not None:
            os.close(fd)


def _record_backup_generation(
    backup_file: Path,
    expected_serial: str,
    expected_uuid: str,
    expected_backup_sha256: str,
    *,
    witness=None,
    expected_media: dict | None = None,
) -> dict:
    directory_fd, lock_fd = _open_backup_generation_lock()
    try:
        _cleanup_backup_generation_temps(directory_fd)
        if expected_media is not None:
            _, blob = _revalidate_backup_media_and_read(
                backup_file, expected_serial, expected_uuid,
                expected_media=expected_media,
            )
        else:
            blob = _read_backup_file(backup_file)
        backup_digest = hashlib.sha256(blob).hexdigest()
        if not hmac.compare_digest(backup_digest, expected_backup_sha256):
            raise BackupHold("encrypted backup changed after its successful restore-test")
        records = _read_backup_generation_records(directory_fd)
        if witness is not None:
            try:
                witness.require_local_head(records)
            except OwnerAuthBackupWitnessHold as exc:
                raise BackupHold(
                    "local backup-generation history is not aligned with the "
                    "independent TPM-anchored witness"
                ) from exc
        generation = len(records) + 1
        previous_digest = (
            records[-1]["record_sha256"] if records else BACKUP_GENERATION_ZERO
        )
        body = {
            "schema": BACKUP_GENERATION_SCHEMA,
            "host": EXPECTED_HOSTNAME,
            "generation": generation,
            "backup_filename": BACKUP_FILENAME,
            "backup_sha256": backup_digest,
            "previous_record_sha256": previous_digest,
            "media_serial": expected_serial,
            "filesystem_uuid": expected_uuid,
        }
        record = {
            **body,
            "record_sha256": hashlib.sha256(
                _canonical_generation_json(body)
            ).hexdigest(),
        }
        _publish_backup_generation_record(directory_fd, record)
        if expected_media is not None:
            _, readback = _revalidate_backup_media_and_read(
                backup_file, expected_serial, expected_uuid,
                expected_media=expected_media,
            )
        else:
            readback = _read_backup_file(backup_file)
        if not hmac.compare_digest(
            hashlib.sha256(readback).hexdigest(), record["backup_sha256"]
        ):
            raise BackupHold("encrypted backup changed during generation publication")
        if witness is not None:
            if expected_media is not None:
                _, current_blob = _revalidate_backup_media_and_read(
                    backup_file, expected_serial, expected_uuid,
                    expected_media=expected_media,
                )
                if not hmac.compare_digest(current_blob, readback):
                    raise BackupHold("encrypted backup changed before witness advancement")
            try:
                witness.advance_generation(record)
            except OwnerAuthBackupWitnessHold as exc:
                raise BackupHold(
                    "local backup generation is durably committed but TPM-anchored "
                    "witness advancement is incomplete; use the explicit anchor "
                    "reconciliation command after reviewing the evidence"
                ) from exc
        return record
    finally:
        _close_backup_generation_lock(directory_fd, lock_fd)


def _require_current_backup_generation_at(
    directory_fd: int,
    blob: bytes,
    expected_serial: str,
    expected_uuid: str,
) -> dict:
    _cleanup_backup_generation_temps(directory_fd)
    records = _read_backup_generation_records(directory_fd)
    if not records:
        raise BackupHold("no committed backup-generation evidence; refusing untracked backup")
    digest = hashlib.sha256(blob).hexdigest()
    matches = [
        record for record in records
        if hmac.compare_digest(record["backup_sha256"], digest)
    ]
    if not matches:
        raise BackupHold("encrypted backup has no matching committed generation evidence")
    matched = matches[-1]
    latest = records[-1]
    if matched["generation"] != latest["generation"]:
        raise BackupHold(
            f"stale backup generation {matched['generation']}; "
            f"latest committed generation is {latest['generation']}"
        )
    if (
        latest["media_serial"] != expected_serial
        or latest["filesystem_uuid"] != expected_uuid
    ):
        raise BackupHold("backup-generation media identity does not match the selected removable media")
    return latest


def _require_current_backup_generation(
    blob: bytes, expected_serial: str, expected_uuid: str
) -> dict:
    directory_fd, lock_fd = _open_backup_generation_lock()
    try:
        return _require_current_backup_generation_at(
            directory_fd, blob, expected_serial, expected_uuid
        )
    finally:
        _close_backup_generation_lock(directory_fd, lock_fd)



def _require_current_backup_generation_and_witness(
    blob: bytes,
    expected_serial: str,
    expected_uuid: str,
    witness,
) -> dict:
    """Check local latest-generation and external witness head under one lock."""
    directory_fd, lock_fd = _open_backup_generation_lock()
    try:
        record = _require_current_backup_generation_at(
            directory_fd, blob, expected_serial, expected_uuid
        )
        _require_witness_generation(witness, record)
        return record
    finally:
        _close_backup_generation_lock(directory_fd, lock_fd)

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


def _require_witness_local_history(witness) -> None:
    if witness is None:
        return
    directory_fd, lock_fd = _open_backup_generation_lock()
    try:
        _cleanup_backup_generation_temps(directory_fd)
        records = _read_backup_generation_records(directory_fd)
        try:
            witness.require_local_head(records)
        except OwnerAuthBackupWitnessHold as exc:
            raise BackupHold(
                "local backup-generation history is not aligned with the "
                "independent TPM-anchored witness"
            ) from exc
    finally:
        _close_backup_generation_lock(directory_fd, lock_fd)


def backup_owner_auth(
    directory: Path,
    expected_serial: str,
    expected_uuid: str,
    passphrase: str,
    *,
    witness=None,
) -> dict:
    _check_root()
    _check_host()
    # Refuse a rolled-back local journal before creating or writing anything
    # on the selected removable medium. The generation writer repeats this
    # check while holding the same lock to close the race.
    _require_witness_local_history(witness)
    media = validate_removable_directory(
        directory, expected_serial, expected_uuid, create=True
    )
    secret = _read_owner_auth()
    destination = directory / BACKUP_FILENAME
    blob = encrypt_credential(secret, passphrase)
    directory_fd, pinned_media = _open_backup_media_directory(
        directory, expected_serial, expected_uuid, expected_media=media
    )
    try:
        _write_backup_file(destination, blob, directory_fd=directory_fd)
        _, restored_blob = _revalidate_backup_media_and_read(
            destination, expected_serial, expected_uuid,
            expected_media=pinned_media, directory_fd=directory_fd,
        )
    finally:
        os.close(directory_fd)

    # Restore-test from the bytes read back off the removable filesystem. The
    # plaintext exists only in memory and is compared without logging it.
    restored_secret = decrypt_credential(restored_blob, passphrase)
    if not hmac.compare_digest(secret, restored_secret):
        raise BackupHold("encrypted backup restore-test did not match the source credential")
    generation_record = _record_backup_generation(
        destination,
        expected_serial,
        expected_uuid,
        hashlib.sha256(restored_blob).hexdigest(),
        witness=witness,
        expected_media=pinned_media,
    )
    return {
        "action": "backup-owner-auth",
        "status": "PASS",
        "host": EXPECTED_HOSTNAME,
        "backup_path": str(destination),
        "backup_bytes": len(restored_blob),
        "backup_sha256": hashlib.sha256(restored_blob).hexdigest(),
        "backup_generation": generation_record["generation"],
        "backup_generation_record_sha256": generation_record["record_sha256"],
        "credential_bytes": AUTH_BYTES,
        "encryption": ENCRYPTION_DESCRIPTION,
        "restore_test": "PASS",
        "credential_matches_source": True,
        "secret_contents_recorded": False,
        "media": pinned_media,
        **_witness_report(witness),
    }


def verify_owner_auth_backup(
    backup_file: Path,
    expected_serial: str,
    expected_uuid: str,
    passphrase: str,
    *,
    witness=None,
) -> dict:
    if backup_file.name != BACKUP_FILENAME:
        raise BackupHold("encrypted backup filename does not match the supported format")
    _check_root()
    _check_host()
    media, blob = _revalidate_backup_media_and_read(
        backup_file, expected_serial, expected_uuid
    )
    secret = _read_owner_auth()
    generation_record = _require_current_backup_generation_and_witness(
        blob, expected_serial, expected_uuid, witness
    )
    _, current_blob = _revalidate_backup_media_and_read(
        backup_file, expected_serial, expected_uuid, expected_media=media
    )
    if not hmac.compare_digest(current_blob, blob):
        raise BackupHold("encrypted backup changed during verification")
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
        "backup_generation": generation_record["generation"],
        "backup_generation_record_sha256": generation_record["record_sha256"],
        "credential_bytes": AUTH_BYTES,
        "restore_test": "PASS",
        "credential_matches_source": True,
        "secret_contents_recorded": False,
        "media": media,
        **_witness_report(witness),
    }


def _write_owner_auth_file(
    secret: bytes, *, pre_publish_check=None, pre_link_check=None
) -> bool:
    """Use the same atomic publisher as initial credential generation."""
    try:
        return _publish_owner_auth_file(
            secret,
            allow_matching_existing=True,
            auth_file=DEFAULT_AUTH_FILE,
            check_directory=_check_credential_directory,
            pre_publish_check=pre_publish_check,
            pre_link_check=pre_link_check,
            hold_type=BackupHold,
        )
    except CeremonyHold as exc:
        raise BackupHold(str(exc)) from exc


def restore_owner_auth_backup(
    backup_file: Path,
    expected_serial: str,
    expected_uuid: str,
    passphrase: str,
    *,
    witness=None,
) -> dict:
    if backup_file.name != BACKUP_FILENAME:
        raise BackupHold("encrypted backup filename does not match the supported format")
    _check_root()
    _check_host()
    media, blob = _revalidate_backup_media_and_read(
        backup_file, expected_serial, expected_uuid
    )
    secret = decrypt_credential(blob, passphrase)
    generation_record = _require_current_backup_generation_and_witness(
        blob, expected_serial, expected_uuid, witness
    )

    # Existing credentials are checked under the publication lock after TPM
    # proof, so an orphaned post-link temporary can be reconciled first.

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

    # Keep the selected removable-media directory pinned through the
    # final no-replace credential link, not merely through TPM proof.
    media_directory_fd, pinned_media = _open_backup_media_directory(
        backup_file.parent,
        expected_serial,
        expected_uuid,
        expected_media=media,
    )
    try:
        def revalidate_selected_backup():
            _, current_blob = _revalidate_backup_media_and_read(
                backup_file,
                expected_serial,
                expected_uuid,
                expected_media=pinned_media,
                directory_fd=media_directory_fd,
            )
            if not hmac.compare_digest(current_blob, blob):
                raise BackupHold("encrypted backup changed before credential publication")

        def check_generation_and_witness(directory_fd):
            current = _require_current_backup_generation_at(
                directory_fd, blob, expected_serial, expected_uuid
            )
            _require_witness_generation(witness, current)

        def pre_publish_check(directory_fd):
            check_generation_and_witness(directory_fd)
            revalidate_selected_backup()

        def pre_link_check(directory_fd):
            # Stage-file fsync/readback has completed. Repeat the remote
            # witness check first, then make media/ciphertext validation the
            # last external operation before the atomic hard link.
            check_generation_and_witness(directory_fd)
            revalidate_selected_backup()

        file_created = _write_owner_auth_file(
            secret,
            pre_publish_check=pre_publish_check,
            pre_link_check=pre_link_check,
        )
    finally:
        os.close(media_directory_fd)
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
        "backup_generation": generation_record["generation"],
        "backup_generation_record_sha256": generation_record["record_sha256"],
        "credential_bytes": AUTH_BYTES,
        "credential_owner": "root:root",
        "credential_mode": "0600",
        "credential_file_created": file_created,
        "credential_publication": "fsynced same-directory temporary plus atomic no-replace hard link",
        "credential_restore_lock": "exclusive flock",
        "owner_auth_set": True,
        "tpm_authentication": "PASS",
        "restore_test": "PASS",
        "secret_contents_recorded": False,
        "media": media,
        **_witness_report(witness),
    }


def _witness_report(witness) -> dict:
    if witness is None:
        return {
            "rollback_protection": "LOCAL_CHAIN_ONLY",
            "witness_anchor_status": "NOT_CONFIGURED",
            "witness_scope_id": None,
            "witness_epoch": None,
        }
    return {
        "rollback_protection": "TPM_ANCHORED_WITNESS",
        "witness_anchor_status": "PASS",
        "witness_scope_id": witness.scope_id,
        "witness_epoch": witness.epoch,
    }


def _require_witness_generation(witness, record: dict) -> None:
    if witness is None:
        return
    try:
        witness.require_generation(record)
    except OwnerAuthBackupWitnessHold as exc:
        raise BackupHold(str(exc)) from exc


def anchor_owner_auth_backup(
    backup_file: Path,
    expected_serial: str,
    expected_uuid: str,
    passphrase: str,
    *,
    witness,
) -> dict:
    """Reconcile one committed local generation with its TPM-anchored witness."""
    if backup_file.name != BACKUP_FILENAME:
        raise BackupHold("encrypted backup filename does not match the supported format")
    if witness is None:
        raise BackupHold("TPM-anchored witness configuration is required")
    _check_root()
    _check_host()
    media, blob = _revalidate_backup_media_and_read(
        backup_file, expected_serial, expected_uuid
    )
    secret = decrypt_credential(blob, passphrase)
    source_secret = _read_owner_auth()
    if not hmac.compare_digest(secret, source_secret):
        raise BackupHold(
            "backup plaintext does not match the current root-only owner credential"
        )

    # The initial bootstrap backup is local-only because the TPM owner auth is
    # still empty. Before anchoring that generation, prove that the credential
    # being pinned is now the actual Deathstar TPM owner authorization.
    try:
        preflight = read_physical_preflight(TPM_DEVICE)
        hierarchy = validate_deathstar_tpm_identity(preflight)
    except CeremonyHold as exc:
        raise BackupHold(
            "qualified Deathstar TPM preflight failed; backup generation was not anchored"
        ) from exc
    if not hierarchy["owner_auth_set"]:
        raise BackupHold(
            "ownerAuthSet is unset; refusing to anchor an owner-auth backup generation"
        )
    try:
        verify_owner_auth_bytes_works(secret, _env(TPM_DEVICE))
    except CeremonyHold as exc:
        raise BackupHold(
            "current owner credential was not proven against the Deathstar TPM; "
            "backup generation was not anchored"
        ) from exc

    directory_fd, lock_fd = _open_backup_generation_lock()
    try:
        generation_record = _require_current_backup_generation_at(
            directory_fd, blob, expected_serial, expected_uuid
        )

        # The selected removable-media pathname or mount may have changed
        # while TPM proof was running. Revalidate the USB identity and reread
        # the exact encrypted object under the local lock before remote CAS.
        _, current_blob = _revalidate_backup_media_and_read(
            backup_file, expected_serial, expected_uuid, expected_media=media
        )
        if not hmac.compare_digest(current_blob, blob):
            raise BackupHold(
                "encrypted backup changed during TPM proof; witness was not advanced"
            )

        try:
            anchor_status = witness.advance_generation(generation_record)
            witness.require_generation(generation_record)
        except OwnerAuthBackupWitnessHold as exc:
            raise BackupHold(
                "owner-auth backup generation could not be reconciled with the "
                "TPM-anchored witness"
            ) from exc
    finally:
        _close_backup_generation_lock(directory_fd, lock_fd)
    return {
        "action": "anchor-owner-auth-backup-generation",
        "status": "PASS",
        "host": EXPECTED_HOSTNAME,
        "backup_path": str(backup_file),
        "backup_sha256": hashlib.sha256(blob).hexdigest(),
        "backup_generation": generation_record["generation"],
        "backup_generation_record_sha256": generation_record["record_sha256"],
        "witness_anchor_status": anchor_status,
        "rollback_protection": "TPM_ANCHORED_WITNESS",
        "witness_scope_id": witness.scope_id,
        "witness_epoch": witness.epoch,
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
    backup.add_argument("--witness-config", type=Path)
    backup.add_argument("--allow-local-only", action="store_true")

    verify = subparsers.add_parser("verify", help="restore-test an existing encrypted backup")
    verify.add_argument("--backup-file", type=Path, required=True)
    verify.add_argument("--expected-device-serial", required=True)
    verify.add_argument("--expected-filesystem-uuid", required=True)
    verify.add_argument("--witness-config", type=Path)
    verify.add_argument("--allow-local-only", action="store_true")

    restore = subparsers.add_parser("restore", help="restore a missing owner-auth file from encrypted removable media")
    restore.add_argument("--backup-file", type=Path, required=True)
    restore.add_argument("--expected-device-serial", required=True)
    restore.add_argument("--expected-filesystem-uuid", required=True)
    restore.add_argument("--confirm-restore-owner-auth", required=True)
    restore.add_argument("--witness-config", type=Path)
    restore.add_argument("--allow-local-only", action="store_true")

    anchor = subparsers.add_parser(
        "anchor",
        help="reconcile one committed local generation with the TPM-anchored witness",
    )
    anchor.add_argument("--backup-file", type=Path, required=True)
    anchor.add_argument("--expected-device-serial", required=True)
    anchor.add_argument("--expected-filesystem-uuid", required=True)
    anchor.add_argument("--witness-config", type=Path, required=True)
    anchor.add_argument("--confirm-witness-anchor", required=True)

    identity = subparsers.add_parser(
        "witness-identity",
        help="print the immutable identity digest to register on the witness host",
    )
    identity.add_argument("--scope-id", default=DEFAULT_WITNESS_SCOPE)
    identity.add_argument("--epoch", type=int, default=DEFAULT_WITNESS_EPOCH)

    args = parser.parse_args(argv)
    if args.command == "witness-identity":
        try:
            identity_sha256 = build_identity_sha256(
                host=EXPECTED_HOSTNAME,
                generation_schema=BACKUP_GENERATION_SCHEMA,
                backup_filename=BACKUP_FILENAME,
                credential_bytes=AUTH_BYTES,
                scope_id=args.scope_id,
                epoch=args.epoch,
            )
        except OwnerAuthBackupWitnessHold as exc:
            print(json.dumps({"status": "HOLD", "reason": str(exc)}, sort_keys=True))
            return 2
        print(json.dumps({
            "status": "PASS",
            "host": EXPECTED_HOSTNAME,
            "scope_id": args.scope_id,
            "epoch": args.epoch,
            "identity_sha256": identity_sha256,
            "tpm_anchor_required": True,
        }, sort_keys=True, indent=2))
        return 0

    try:
        _check_root()
        _check_host()
        witness = None
        witness_config = getattr(args, "witness_config", None)
        allow_local_only = getattr(args, "allow_local_only", False)
        if witness_config is not None and allow_local_only:
            raise BackupHold("choose a TPM-anchored witness config or explicit local-only mode, not both")
        if witness_config is not None:
            try:
                witness = load_owner_auth_backup_witness(
                    witness_config,
                    host=EXPECTED_HOSTNAME,
                    generation_schema=BACKUP_GENERATION_SCHEMA,
                    backup_filename=BACKUP_FILENAME,
                    credential_bytes=AUTH_BYTES,
                )
            except OwnerAuthBackupWitnessHold as exc:
                raise BackupHold(str(exc)) from exc
        elif args.command in ("backup", "verify", "restore") and not allow_local_only:
            raise BackupHold(
                "TPM-anchored witness config is required; use --allow-local-only "
                "only for isolated qualification without rollback protection"
            )
        if args.command == "backup":
            if args.confirm_removable_backup != BACKUP_CONFIRMATION:
                raise BackupHold("explicit removable-media backup confirmation did not match")
            passphrase = _prompt_passphrase(confirm=True)
            report = backup_owner_auth(
                args.directory,
                args.expected_device_serial,
                args.expected_filesystem_uuid,
                passphrase,
                witness=witness,
            )
        elif args.command == "verify":
            passphrase = _prompt_passphrase(confirm=False)
            report = verify_owner_auth_backup(
                args.backup_file,
                args.expected_device_serial,
                args.expected_filesystem_uuid,
                passphrase,
                witness=witness,
            )
        elif args.command == "restore":
            if args.confirm_restore_owner_auth != RESTORE_CONFIRMATION:
                raise BackupHold("explicit owner-auth restore confirmation did not match")
            passphrase = _prompt_passphrase(confirm=False)
            report = restore_owner_auth_backup(
                args.backup_file,
                args.expected_device_serial,
                args.expected_filesystem_uuid,
                passphrase,
                witness=witness,
            )
        else:
            if args.confirm_witness_anchor != WITNESS_ANCHOR_CONFIRMATION:
                raise BackupHold("explicit TPM witness-anchor confirmation did not match")
            passphrase = _prompt_passphrase(confirm=False)
            report = anchor_owner_auth_backup(
                args.backup_file,
                args.expected_device_serial,
                args.expected_filesystem_uuid,
                passphrase,
                witness=witness,
            )
    except (BackupHold, CeremonyHold) as exc:
        print(json.dumps({"status": "HOLD", "reason": str(exc)}, sort_keys=True))
        return 2
    print(json.dumps(report, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())