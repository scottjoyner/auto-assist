"""Encrypted offline backup and restore verification for TPM owner auth."""
import json
import os
import shutil
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import backup_graph_checkpoint_tpm_owner_auth as backup  # noqa: E402

SOURCE_CREDENTIAL = b"X" * 32
TEST_PHRASE = "unit-test-only-unit-test-only"


@pytest.fixture(autouse=True)
def trusted_gpg_for_tests(monkeypatch):
    # The test container's immutable package image is owned by nobody; the
    # production ceremony still requires root-controlled GnuPG on Deathstar.
    monkeypatch.setattr(backup, "_trusted_gpg", lambda: shutil.which("gpg"))


@pytest.fixture
def root_owned_file_metadata(monkeypatch):
    monkeypatch.setattr(backup.os, "fchown", lambda *args: None)
    original_fstat = backup.os.fstat

    def fake_fstat(fd):
        info = original_fstat(fd)
        return SimpleNamespace(
            st_mode=info.st_mode, st_uid=0, st_gid=0,
            st_nlink=info.st_nlink, st_size=info.st_size,
            st_dev=info.st_dev, st_ino=info.st_ino,
        )

    monkeypatch.setattr(backup.os, "fstat", fake_fstat)

def test_backup_filename_matches_openpgp_container():
    assert backup.BACKUP_FILENAME == "deathstar-owner-auth.gpg"
    assert backup.BACKUP_FILENAME.endswith(".gpg")


def test_gpg_passphrase_is_not_in_argv_or_environment(monkeypatch):
    captured = {}

    def fake_run(args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return SimpleNamespace(returncode=0, stdout=b"synthetic-ciphertext", stderr=b"")

    monkeypatch.setattr(backup.subprocess, "run", fake_run)
    result = backup.encrypt_credential(SOURCE_CREDENTIAL, TEST_PHRASE)
    args = captured["args"]
    kwargs = captured["kwargs"]
    assert TEST_PHRASE not in repr(args)
    assert TEST_PHRASE not in repr(kwargs.get("env"))
    assert "--passphrase-fd" in args
    assert kwargs["pass_fds"]
    assert kwargs["input"] == SOURCE_CREDENTIAL
    assert result == backup.MAGIC + b"synthetic-ciphertext"


def test_encryption_round_trip_and_randomized_ciphertext():
    first = backup.encrypt_credential(SOURCE_CREDENTIAL, TEST_PHRASE)
    second = backup.encrypt_credential(SOURCE_CREDENTIAL, TEST_PHRASE)
    assert first != second
    assert backup.decrypt_credential(first, TEST_PHRASE) == SOURCE_CREDENTIAL
    assert backup.decrypt_credential(second, TEST_PHRASE) == SOURCE_CREDENTIAL
    assert SOURCE_CREDENTIAL not in first


@pytest.mark.parametrize("bad", ["", "too-short", "0123456789012345678"])
def test_encryption_rejects_short_passphrases(bad):
    with pytest.raises(backup.BackupHold, match="at least 20 characters"):
        backup.encrypt_credential(SOURCE_CREDENTIAL, bad)


@pytest.mark.parametrize("bad", ["X" * 20 + "\x00", "X" * 20 + "\n", "X" * 20 + "\r"])
def test_encryption_rejects_nul_and_linebreak_passphrases(bad):
    with pytest.raises(backup.BackupHold, match="NUL or line breaks"):
        backup.encrypt_credential(SOURCE_CREDENTIAL, bad)


def test_encryption_rejects_oversized_utf8_passphrase_before_opening_pipe(monkeypatch):
    monkeypatch.setattr(
        backup.os, "pipe",
        lambda: pytest.fail("oversized passphrase must be rejected before pipe creation"),
    )
    with pytest.raises(backup.BackupHold, match="1024 UTF-8 bytes"):
        backup.encrypt_credential(SOURCE_CREDENTIAL, "é" * 513)


def test_decryption_rejects_wrong_passphrase_and_tampering():
    blob = backup.encrypt_credential(SOURCE_CREDENTIAL, TEST_PHRASE)
    with pytest.raises(backup.BackupHold, match="authentication failed"):
        backup.decrypt_credential(blob, "wrong-test-phrase-wrong-test")
    changed = bytearray(blob)
    changed[-1] ^= 1
    with pytest.raises(backup.BackupHold, match="authentication failed"):
        backup.decrypt_credential(bytes(changed), TEST_PHRASE)


@pytest.mark.parametrize("blob", [b"", b"bad-header" * 10, backup.MAGIC + bytes(8)])
def test_decryption_rejects_invalid_format(blob):
    with pytest.raises(backup.BackupHold, match="unsupported format or length"):
        backup.decrypt_credential(blob, TEST_PHRASE)


def test_encrypted_backup_is_created_exclusively_and_restore_tested(
    tmp_path, monkeypatch, root_owned_file_metadata,
):
    directory = tmp_path / "usb" / "assistx-witness-backup"
    directory.parent.mkdir()
    directory.mkdir(mode=0o700)
    directory.chmod(0o700)
    monkeypatch.setattr(backup, "_check_root", lambda: None)
    monkeypatch.setattr(backup, "_check_host", lambda: None)
    prepare_owner_auth_target(tmp_path, monkeypatch)
    monkeypatch.setattr(backup, "_read_owner_auth", lambda: SOURCE_CREDENTIAL)
    monkeypatch.setattr(
        backup, "validate_removable_directory",
        lambda path, serial, uuid, create: {
            "mount_source": "/dev/sdd1", "mount_target": "/mnt/usb",
            "filesystem": "ext4", "filesystem_uuid": uuid,
            "device": "/dev/sdd", "device_serial": serial,
            "device_bus": "usb", "mount_read_write": True,
        },
    )
    report = backup.backup_owner_auth(directory, "serial", "uuid", TEST_PHRASE)
    target = directory / backup.BACKUP_FILENAME
    assert report["status"] == "PASS"
    assert report["restore_test"] == "PASS"
    assert report["credential_matches_source"] is True
    assert report["backup_generation"] == 1
    assert report["backup_generation_record_sha256"]
    assert report["encryption"] == backup.ENCRYPTION_DESCRIPTION
    assert report["secret_contents_recorded"] is False
    assert isinstance(report["media"]["mount_id"], int)
    assert target.read_bytes() != SOURCE_CREDENTIAL
    info = target.stat()
    assert stat.S_IMODE(info.st_mode) == 0o600
    assert info.st_nlink == 1
    with pytest.raises(backup.BackupHold, match="refusing overwrite"):
        backup._write_backup_file(target, b"second copy")
    assert backup.decrypt_credential(target.read_bytes(), TEST_PHRASE) == SOURCE_CREDENTIAL


def test_atomic_encrypted_backup_publication_links_only_a_fsynced_exact_stage(
    tmp_path,
    monkeypatch,
    root_owned_file_metadata,
):
    directory = tmp_path / "usb" / "assistx-witness-backup"
    directory.mkdir(parents=True, mode=0o700)
    directory.chmod(0o700)
    target = directory / backup.BACKUP_FILENAME
    blob = backup.encrypt_credential(SOURCE_CREDENTIAL, TEST_PHRASE)
    original_fsync = backup.os.fsync
    original_link = backup.os.link
    fsynced_inodes = set()
    observed = []

    def track_fsync(fd):
        info = backup.os.fstat(fd)
        if stat.S_ISREG(info.st_mode) and info.st_size == len(blob):
            fsynced_inodes.add((info.st_dev, info.st_ino))
        return original_fsync(fd)

    def inspect_link(source, destination, **kwargs):
        assert destination == backup.BACKUP_FILENAME
        assert not target.exists(), "final encrypted artifact appeared before publication"
        source_fd = backup.os.open(
            source,
            os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW,
            dir_fd=kwargs["src_dir_fd"],
        )
        try:
            info = backup.os.fstat(source_fd)
            assert info.st_size == len(blob)
            assert backup.os.read(source_fd, len(blob) + 1) == blob
            assert (info.st_dev, info.st_ino) in fsynced_inodes
        finally:
            backup.os.close(source_fd)
        observed.append(destination)
        return original_link(source, destination, **kwargs)

    monkeypatch.setattr(backup.os, "fsync", track_fsync)
    monkeypatch.setattr(backup.os, "link", inspect_link)
    backup._write_backup_file(target, blob)

    assert observed == [backup.BACKUP_FILENAME]
    assert target.read_bytes() == blob
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert target.stat().st_nlink == 1
    assert not list(directory.glob(backup.BACKUP_ARTIFACT_TEMP_PREFIX + "*"))

def test_atomic_encrypted_backup_short_writes_are_completed(tmp_path, monkeypatch, root_owned_file_metadata):
    directory = tmp_path / "usb" / "assistx-witness-backup"
    directory.mkdir(parents=True, mode=0o700)
    directory.chmod(0o700)
    target = directory / backup.BACKUP_FILENAME
    blob = backup.encrypt_credential(SOURCE_CREDENTIAL, TEST_PHRASE)
    original_write = backup.os.write
    calls = []

    def short_write(fd, value):
        assert not target.exists(), "partial encrypted artifact became visible while staging"
        calls.append(len(value))
        return original_write(fd, value[:11])

    monkeypatch.setattr(backup.os, "write", short_write)
    backup._write_backup_file(target, blob)
    assert len(calls) > 1
    assert target.read_bytes() == blob
    assert target.stat().st_nlink == 1

def test_atomic_encrypted_backup_write_failure_never_exposes_final_target(
    tmp_path,
    monkeypatch,
    root_owned_file_metadata,
):
    directory = tmp_path / "usb" / "assistx-witness-backup"
    directory.mkdir(parents=True, mode=0o700)
    directory.chmod(0o700)
    target = directory / backup.BACKUP_FILENAME
    monkeypatch.setattr(
        backup.os,
        "write",
        lambda *_: (_ for _ in ()).throw(OSError("synthetic encrypted-backup ENOSPC")),
    )
    with pytest.raises(backup.BackupHold, match="cannot durably write encrypted-backup staging"):
        backup._write_backup_file(target, b"synthetic-ciphertext")
    assert not target.exists()
    assert not list(directory.glob(backup.BACKUP_ARTIFACT_TEMP_PREFIX + "*"))

def test_atomic_encrypted_backup_fsync_failure_before_link_leaves_no_final_target(
    tmp_path,
    monkeypatch,
    root_owned_file_metadata,
):
    directory = tmp_path / "usb" / "assistx-witness-backup"
    directory.mkdir(parents=True, mode=0o700)
    directory.chmod(0o700)
    target = directory / backup.BACKUP_FILENAME
    blob = backup.encrypt_credential(SOURCE_CREDENTIAL, TEST_PHRASE)
    original_fsync = backup.os.fsync

    def fail_stage_fsync(fd):
        info = backup.os.fstat(fd)
        if stat.S_ISREG(info.st_mode) and info.st_size == len(blob):
            raise OSError("simulated power loss before artifact link")
        return original_fsync(fd)

    monkeypatch.setattr(backup.os, "fsync", fail_stage_fsync)
    with pytest.raises(backup.BackupHold, match="cannot durably write encrypted-backup staging"):
        backup._write_backup_file(target, blob)
    assert not target.exists()
    assert not list(directory.glob(backup.BACKUP_ARTIFACT_TEMP_PREFIX + "*"))

def test_atomic_encrypted_backup_recovers_orphaned_prepublication_stage_after_crash(
    tmp_path,
    monkeypatch,
    root_owned_file_metadata,
):
    directory = tmp_path / "usb" / "assistx-witness-backup"
    directory.mkdir(parents=True, mode=0o700)
    directory.chmod(0o700)
    target = directory / backup.BACKUP_FILENAME
    stale = directory / (backup.BACKUP_ARTIFACT_TEMP_PREFIX + "a" * 32)
    stale.write_bytes(b"partial-ciphertext-from-interrupted-write")
    stale.chmod(0o600)
    blob = backup.encrypt_credential(SOURCE_CREDENTIAL, TEST_PHRASE)

    backup._write_backup_file(target, blob)

    assert target.read_bytes() == blob
    assert not stale.exists()
    assert not list(directory.glob(backup.BACKUP_ARTIFACT_TEMP_PREFIX + "*"))

def test_atomic_encrypted_backup_recovers_postlink_crash_and_never_replaces_final(
    tmp_path,
    monkeypatch,
    root_owned_file_metadata,
):
    directory = tmp_path / "usb" / "assistx-witness-backup"
    directory.mkdir(parents=True, mode=0o700)
    directory.chmod(0o700)
    target = directory / backup.BACKUP_FILENAME
    blob = backup.encrypt_credential(SOURCE_CREDENTIAL, TEST_PHRASE)
    original_fsync = backup.os.fsync
    failed = {"value": False}

    def fail_directory_fsync_after_link(fd):
        info = backup.os.fstat(fd)
        if stat.S_ISDIR(info.st_mode) and not failed["value"]:
            failed["value"] = True
            raise OSError("simulated crash after final hard link")
        return original_fsync(fd)

    monkeypatch.setattr(backup.os, "fsync", fail_directory_fsync_after_link)
    with pytest.raises(backup.BackupHold, match="cannot durably publish encrypted backup directory entry"):
        backup._write_backup_file(target, blob)
    assert target.read_bytes() == blob
    staged = list(directory.glob(backup.BACKUP_ARTIFACT_TEMP_PREFIX + "*"))
    assert len(staged) == 1
    assert target.stat().st_ino == staged[0].stat().st_ino
    assert target.stat().st_nlink == 2

    monkeypatch.setattr(backup.os, "fsync", original_fsync)
    with pytest.raises(backup.BackupHold, match="already exists; refusing overwrite"):
        backup._write_backup_file(target, b"replacement-must-not-win")
    assert target.read_bytes() == blob
    assert target.stat().st_nlink == 1
    assert not list(directory.glob(backup.BACKUP_ARTIFACT_TEMP_PREFIX + "*"))

def test_atomic_encrypted_backup_second_directory_fsync_failure_keeps_complete_final(
    tmp_path,
    monkeypatch,
    root_owned_file_metadata,
):
    directory = tmp_path / "usb" / "assistx-witness-backup"
    directory.mkdir(parents=True, mode=0o700)
    directory.chmod(0o700)
    target = directory / backup.BACKUP_FILENAME
    blob = backup.encrypt_credential(SOURCE_CREDENTIAL, TEST_PHRASE)
    original_fsync = backup.os.fsync
    directory_syncs = {"count": 0}

    def fail_after_stage_unlink(fd):
        info = backup.os.fstat(fd)
        if stat.S_ISDIR(info.st_mode):
            directory_syncs["count"] += 1
            if directory_syncs["count"] == 2:
                raise OSError("simulated crash after staging unlink")
        return original_fsync(fd)

    monkeypatch.setattr(backup.os, "fsync", fail_after_stage_unlink)
    with pytest.raises(backup.BackupHold, match="cannot durably publish encrypted backup directory entry"):
        backup._write_backup_file(target, blob)
    assert directory_syncs["count"] == 2
    assert target.read_bytes() == blob
    assert target.stat().st_nlink == 1
    assert not list(directory.glob(backup.BACKUP_ARTIFACT_TEMP_PREFIX + "*"))

def test_atomic_encrypted_backup_publication_lock_excludes_an_active_writer(
    tmp_path,
    monkeypatch,
    root_owned_file_metadata,
):
    directory = tmp_path / "usb" / "assistx-witness-backup"
    directory.mkdir(parents=True, mode=0o700)
    directory.chmod(0o700)
    target = directory / backup.BACKUP_FILENAME
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    backup.fcntl.flock(directory_fd, backup.fcntl.LOCK_EX | backup.fcntl.LOCK_NB)
    try:
        with pytest.raises(backup.BackupHold, match="publication is already in progress"):
            backup._write_backup_file(target, b"synthetic-ciphertext")
    finally:
        backup.fcntl.flock(directory_fd, backup.fcntl.LOCK_UN)
        os.close(directory_fd)
    assert not target.exists()
    assert not list(directory.glob(backup.BACKUP_ARTIFACT_TEMP_PREFIX + "*"))

def test_subprocess_crash_after_stage_fsync_is_recovered_without_final_path(
    tmp_path,
    monkeypatch,
    root_owned_file_metadata,
):
    import base64
    import signal

    directory = tmp_path / "usb" / "assistx-witness-backup"
    directory.mkdir(parents=True, mode=0o700)
    directory.chmod(0o700)
    target = directory / backup.BACKUP_FILENAME
    blob = backup.encrypt_credential(SOURCE_CREDENTIAL, TEST_PHRASE)
    script = r"""
import base64, os, signal, stat, sys
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, sys.argv[4])
import backup_graph_checkpoint_tpm_owner_auth as backup
real_fstat = os.fstat
real_fsync = os.fsync
backup.os.fchown = lambda *args: None
def fake_fstat(fd):
    info = real_fstat(fd)
    return SimpleNamespace(st_mode=info.st_mode, st_uid=0, st_gid=0,
        st_nlink=info.st_nlink, st_size=info.st_size,
        st_dev=info.st_dev, st_ino=info.st_ino)
backup.os.fstat = fake_fstat
def crash_after_stage_fsync(fd):
    info = real_fstat(fd)
    real_fsync(fd)
    if stat.S_ISREG(info.st_mode):
        os.kill(os.getpid(), signal.SIGKILL)
backup.os.fsync = crash_after_stage_fsync
backup._write_backup_file(Path(sys.argv[1]), base64.b64decode(sys.argv[2]))
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "scripts") + os.pathsep + str(ROOT / "src")
    result = backup.subprocess.run(
        [
            sys.executable,
            "-c",
            script,
            str(target),
            base64.b64encode(blob).decode("ascii"),
            "file",
            str(ROOT / "scripts"),
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert result.returncode == -signal.SIGKILL
    assert not target.exists()
    stale = list(directory.glob(backup.BACKUP_ARTIFACT_TEMP_PREFIX + "*"))
    assert len(stale) == 1
    assert stale[0].stat().st_size > 0

    backup._write_backup_file(target, blob)
    assert target.read_bytes() == blob
    assert not list(directory.glob(backup.BACKUP_ARTIFACT_TEMP_PREFIX + "*"))

def test_subprocess_crash_after_final_link_is_reconciled_as_complete_artifact(
    tmp_path,
    monkeypatch,
    root_owned_file_metadata,
):
    import base64
    import signal

    directory = tmp_path / "usb" / "assistx-witness-backup"
    directory.mkdir(parents=True, mode=0o700)
    directory.chmod(0o700)
    target = directory / backup.BACKUP_FILENAME
    blob = backup.encrypt_credential(SOURCE_CREDENTIAL, TEST_PHRASE)
    script = r"""
import base64, os, signal, stat, sys
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, sys.argv[4])
import backup_graph_checkpoint_tpm_owner_auth as backup
real_fstat = os.fstat
real_fsync = os.fsync
backup.os.fchown = lambda *args: None
def fake_fstat(fd):
    info = real_fstat(fd)
    return SimpleNamespace(st_mode=info.st_mode, st_uid=0, st_gid=0,
        st_nlink=info.st_nlink, st_size=info.st_size,
        st_dev=info.st_dev, st_ino=info.st_ino)
backup.os.fstat = fake_fstat
def crash_after_directory_fsync(fd):
    info = real_fstat(fd)
    real_fsync(fd)
    if stat.S_ISDIR(info.st_mode):
        os.kill(os.getpid(), signal.SIGKILL)
backup.os.fsync = crash_after_directory_fsync
backup._write_backup_file(Path(sys.argv[1]), base64.b64decode(sys.argv[2]))
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "scripts") + os.pathsep + str(ROOT / "src")
    result = backup.subprocess.run(
        [
            sys.executable,
            "-c",
            script,
            str(target),
            base64.b64encode(blob).decode("ascii"),
            "directory",
            str(ROOT / "scripts"),
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert result.returncode == -signal.SIGKILL
    assert target.read_bytes() == blob
    stale = list(directory.glob(backup.BACKUP_ARTIFACT_TEMP_PREFIX + "*"))
    assert len(stale) == 1
    assert stale[0].stat().st_ino == target.stat().st_ino
    assert target.stat().st_nlink == 2

    with pytest.raises(backup.BackupHold, match="already exists; refusing overwrite"):
        backup._write_backup_file(target, b"replacement-must-not-win")
    assert target.read_bytes() == blob
    assert target.stat().st_nlink == 1
    assert not list(directory.glob(backup.BACKUP_ARTIFACT_TEMP_PREFIX + "*"))

def test_atomic_encrypted_backup_refuses_symlinked_stale_stage(tmp_path, monkeypatch, root_owned_file_metadata):
    directory = tmp_path / "usb" / "assistx-witness-backup"
    directory.mkdir(parents=True, mode=0o700)
    directory.chmod(0o700)
    target = directory / backup.BACKUP_FILENAME
    stale = directory / (backup.BACKUP_ARTIFACT_TEMP_PREFIX + "b" * 32)
    stale.symlink_to(target)
    with pytest.raises(backup.BackupHold, match="cannot be opened safely"):
        backup._write_backup_file(target, b"synthetic-ciphertext")
    assert stale.is_symlink()
    assert not target.exists()

def test_atomic_encrypted_backup_no_replace_race_preserves_winning_artifact(
    tmp_path,
    monkeypatch,
    root_owned_file_metadata,
):
    directory = tmp_path / "usb" / "assistx-witness-backup"
    directory.mkdir(parents=True, mode=0o700)
    directory.chmod(0o700)
    target = directory / backup.BACKUP_FILENAME
    original_link = backup.os.link

    def create_winner_then_link(source, destination, **kwargs):
        winner_fd = backup.os.open(
            destination,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW,
            0o600,
            dir_fd=kwargs["dst_dir_fd"],
        )
        try:
            backup.os.write(winner_fd, b"winning-artifact")
            backup.os.fchmod(winner_fd, 0o600)
        finally:
            backup.os.close(winner_fd)
        return original_link(source, destination, **kwargs)

    monkeypatch.setattr(backup.os, "link", create_winner_then_link)
    with pytest.raises(backup.BackupHold, match="already exists; refusing overwrite"):
        backup._write_backup_file(target, b"losing-artifact")
    assert target.read_bytes() == b"winning-artifact"
    assert not list(directory.glob(backup.BACKUP_ARTIFACT_TEMP_PREFIX + "*"))


def test_atomic_encrypted_backup_refuses_malformed_staging_name(tmp_path, monkeypatch, root_owned_file_metadata):
    directory = tmp_path / "usb" / "assistx-witness-backup"
    directory.mkdir(parents=True, mode=0o700)
    directory.chmod(0o700)
    target = directory / backup.BACKUP_FILENAME
    stale = directory / (backup.BACKUP_ARTIFACT_TEMP_PREFIX + "not-a-random-id")
    stale.write_bytes(b"partial")
    stale.chmod(0o600)
    with pytest.raises(backup.BackupHold, match="invalid name"):
        backup._write_backup_file(target, b"synthetic-ciphertext")
    assert stale.read_bytes() == b"partial"
    assert not target.exists()


def test_atomic_encrypted_backup_refuses_fifo_staging_entry_without_blocking(
    tmp_path, monkeypatch, root_owned_file_metadata,
):
    directory = tmp_path / "usb" / "assistx-witness-backup"
    directory.mkdir(parents=True, mode=0o700)
    directory.chmod(0o700)
    target = directory / backup.BACKUP_FILENAME
    stale = directory / (backup.BACKUP_ARTIFACT_TEMP_PREFIX + "c" * 32)
    os.mkfifo(stale, 0o600)
    with pytest.raises(backup.BackupHold, match="unsafe metadata"):
        backup._write_backup_file(target, b"synthetic-ciphertext")
    assert stale.is_fifo()
    assert not target.exists()


def test_atomic_encrypted_backup_refuses_unrecognized_staging_hardlink(
    tmp_path, monkeypatch, root_owned_file_metadata,
):
    directory = tmp_path / "usb" / "assistx-witness-backup"
    directory.mkdir(parents=True, mode=0o700)
    directory.chmod(0o700)
    target = directory / backup.BACKUP_FILENAME
    stale = directory / (backup.BACKUP_ARTIFACT_TEMP_PREFIX + "d" * 32)
    other = directory / "unexpected-extra-link"
    stale.write_bytes(b"partial-ciphertext")
    stale.chmod(0o600)
    os.link(stale, other)
    with pytest.raises(backup.BackupHold, match="unexpected hard-link state"):
        backup._write_backup_file(target, b"synthetic-ciphertext")
    assert stale.stat().st_nlink == 2
    assert other.stat().st_ino == stale.stat().st_ino
    assert not target.exists()


def test_atomic_encrypted_backup_stage_readback_mismatch_never_publishes(
    tmp_path, monkeypatch, root_owned_file_metadata,
):
    directory = tmp_path / "usb" / "assistx-witness-backup"
    directory.mkdir(parents=True, mode=0o700)
    directory.chmod(0o700)
    target = directory / backup.BACKUP_FILENAME
    blob = backup.encrypt_credential(SOURCE_CREDENTIAL, TEST_PHRASE)
    original_pread = backup.os.pread

    def changed_readback(fd, size, offset):
        data = original_pread(fd, size, offset)
        if stat.S_ISREG(backup.os.fstat(fd).st_mode) and len(data) == len(blob):
            return bytes([data[0] ^ 1]) + data[1:]
        return data

    monkeypatch.setattr(backup.os, "pread", changed_readback)
    with pytest.raises(backup.BackupHold, match="custody or readback validation"):
        backup._write_backup_file(target, blob)
    assert not target.exists()
    assert not list(directory.glob(backup.BACKUP_ARTIFACT_TEMP_PREFIX + "*"))


def test_verify_backup_requires_match_with_live_owner_auth(
    tmp_path, monkeypatch, root_owned_file_metadata,
):
    directory = tmp_path / "usb" / "assistx-witness-backup"
    directory.mkdir(parents=True, mode=0o700)
    directory.chmod(0o700)
    target = directory / backup.BACKUP_FILENAME
    prepare_owner_auth_target(tmp_path, monkeypatch)
    write_registered_backup(target, backup.encrypt_credential(SOURCE_CREDENTIAL, TEST_PHRASE))
    monkeypatch.setattr(backup, "_check_root", lambda: None)
    monkeypatch.setattr(backup, "_check_host", lambda: None)
    monkeypatch.setattr(backup, "_read_owner_auth", lambda: SOURCE_CREDENTIAL)
    monkeypatch.setattr(
        backup, "validate_removable_directory",
        lambda path, serial, uuid, create: {"filesystem": "ext4", "device_bus": "usb"},
    )
    report = backup.verify_owner_auth_backup(target, "serial", "uuid", TEST_PHRASE)
    assert report["status"] == "PASS"
    assert report["credential_matches_source"] is True


def test_verify_backup_rejects_different_live_credential(
    tmp_path, monkeypatch, root_owned_file_metadata,
):
    directory = tmp_path / "usb" / "assistx-witness-backup"
    directory.mkdir(parents=True, mode=0o700)
    directory.chmod(0o700)
    target = directory / backup.BACKUP_FILENAME
    prepare_owner_auth_target(tmp_path, monkeypatch)
    write_registered_backup(target, backup.encrypt_credential(SOURCE_CREDENTIAL, TEST_PHRASE))
    monkeypatch.setattr(backup, "_check_root", lambda: None)
    monkeypatch.setattr(backup, "_check_host", lambda: None)
    monkeypatch.setattr(backup, "_read_owner_auth", lambda: b"Y" * 32)
    monkeypatch.setattr(
        backup, "validate_removable_directory",
        lambda path, serial, uuid, create: {"filesystem": "ext4", "device_bus": "usb"},
    )
    with pytest.raises(backup.BackupHold, match="does not match"):
        backup.verify_owner_auth_backup(target, "serial", "uuid", TEST_PHRASE)


def deathstar_preflight(*, owner=True):
    return {
        "status": "HOLD",  # NV application indexes may already be provisioned.
        "tpm": {
            "family": "2.0",
            "manufacturer": "INTC",
            "firmware_version_1": "0xB0008",
            "firmware_version_2": "0x320D62",
            "sha256_supported": True,
            "required_commands_supported": True,
            "nv_extend_digest_size_supported": True,
            "application_range_clear": False,
            "hierarchy_auth": {
                "owner_auth_set": owner,
                "lockout_auth_set": True,
                "in_lockout": False,
            },
        },
    }


def prepare_owner_auth_target(tmp_path, monkeypatch):
    auth_file = tmp_path / "etc" / "assistx-witness" / "owner.auth"
    auth_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    auth_file.parent.chmod(0o700)
    monkeypatch.setattr(backup, "DEFAULT_AUTH_FILE", auth_file)

    def check_directory(*, create):
        if create:
            auth_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            auth_file.parent.chmod(0o700)
        assert auth_file.parent.is_dir()
        assert stat.S_IMODE(auth_file.parent.stat().st_mode) == 0o700

    monkeypatch.setattr(backup, "_check_credential_directory", check_directory)
    return auth_file


def write_registered_backup(target, blob, serial="serial", uuid="uuid"):
    backup._write_backup_file(target, blob)
    return backup._record_backup_generation(
        target, serial, uuid, backup.hashlib.sha256(blob).hexdigest()
    )


def test_atomic_owner_auth_publication_links_only_a_fully_written_fsynced_file(
    tmp_path, monkeypatch, root_owned_file_metadata,
):
    auth_file = prepare_owner_auth_target(tmp_path, monkeypatch)
    original_fsync = backup.os.fsync
    original_link = backup.os.link
    fsynced_inodes = set()
    observed = []

    def track_fsync(fd):
        info = backup.os.fstat(fd)
        if stat.S_ISREG(info.st_mode) and info.st_size == backup.AUTH_BYTES:
            fsynced_inodes.add((info.st_dev, info.st_ino))
        return original_fsync(fd)

    def inspect_link(source, destination, **kwargs):
        assert not auth_file.exists(), "final credential path became visible before publication"
        source_fd = backup.os.open(
            source, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW,
            dir_fd=kwargs["src_dir_fd"],
        )
        try:
            info = backup.os.fstat(source_fd)
            assert info.st_size == backup.AUTH_BYTES
            assert backup.os.read(source_fd, backup.AUTH_BYTES + 1) == SOURCE_CREDENTIAL
            assert (info.st_dev, info.st_ino) in fsynced_inodes
        finally:
            backup.os.close(source_fd)
        observed.append(destination)
        return original_link(source, destination, **kwargs)

    monkeypatch.setattr(backup.os, "fsync", track_fsync)
    monkeypatch.setattr(backup.os, "link", inspect_link)
    assert backup._write_owner_auth_file(SOURCE_CREDENTIAL) is True
    assert observed == [auth_file.name]
    assert auth_file.read_bytes() == SOURCE_CREDENTIAL
    assert auth_file.stat().st_nlink == 1
    assert not list(auth_file.parent.glob(backup.RESTORE_TEMP_PREFIX + "[0-9a-f]" * 32))


def test_atomic_owner_auth_publication_handles_short_writes(tmp_path, monkeypatch, root_owned_file_metadata):
    auth_file = prepare_owner_auth_target(tmp_path, monkeypatch)
    original_write = backup.os.write
    calls = []

    def short_write(fd, value):
        assert not auth_file.exists(), "partial credential became visible while writing"
        calls.append(len(value))
        return original_write(fd, value[:7])

    monkeypatch.setattr(backup.os, "write", short_write)
    assert backup._write_owner_auth_file(SOURCE_CREDENTIAL) is True
    assert len(calls) > 1
    assert auth_file.read_bytes() == SOURCE_CREDENTIAL


def test_atomic_owner_auth_write_failure_never_exposes_partial_target(tmp_path, monkeypatch, root_owned_file_metadata):
    auth_file = prepare_owner_auth_target(tmp_path, monkeypatch)
    monkeypatch.setattr(
        backup.os, "write",
        lambda *_: (_ for _ in ()).throw(OSError("synthetic ENOSPC")),
    )
    with pytest.raises(backup.BackupHold, match="synthetic ENOSPC|cannot durably publish"):
        backup._write_owner_auth_file(SOURCE_CREDENTIAL)
    assert not auth_file.exists()
    assert not list(auth_file.parent.glob(backup.RESTORE_TEMP_PREFIX + "[0-9a-f]" * 32))


def test_atomic_owner_auth_fsync_failure_before_link_leaves_no_target(tmp_path, monkeypatch, root_owned_file_metadata):
    auth_file = prepare_owner_auth_target(tmp_path, monkeypatch)
    original_fsync = backup.os.fsync

    def fail_credential_fsync(fd):
        info = backup.os.fstat(fd)
        if stat.S_ISREG(info.st_mode) and info.st_size == backup.AUTH_BYTES:
            raise OSError("synthetic file fsync failure")
        return original_fsync(fd)

    monkeypatch.setattr(backup.os, "fsync", fail_credential_fsync)
    with pytest.raises(backup.BackupHold, match="synthetic file fsync failure|cannot durably publish"):
        backup._write_owner_auth_file(SOURCE_CREDENTIAL)
    assert not auth_file.exists()
    assert not list(auth_file.parent.glob(backup.RESTORE_TEMP_PREFIX + "[0-9a-f]" * 32))


def test_atomic_owner_auth_recovers_after_directory_fsync_failure_after_link(
    tmp_path, monkeypatch, root_owned_file_metadata,
):
    auth_file = prepare_owner_auth_target(tmp_path, monkeypatch)
    original_fsync = backup.os.fsync
    failed = {"value": False}

    def fail_first_directory_fsync(fd):
        info = backup.os.fstat(fd)
        if stat.S_ISDIR(info.st_mode) and not failed["value"]:
            failed["value"] = True
            raise OSError("synthetic directory fsync failure")
        return original_fsync(fd)

    monkeypatch.setattr(backup.os, "fsync", fail_first_directory_fsync)
    with pytest.raises(backup.BackupHold, match="cannot durably publish"):
        backup._write_owner_auth_file(SOURCE_CREDENTIAL)
    assert auth_file.read_bytes() == SOURCE_CREDENTIAL
    assert auth_file.stat().st_nlink == 1
    assert not list(auth_file.parent.glob(backup.RESTORE_TEMP_PREFIX + "[0-9a-f]" * 32))

    monkeypatch.setattr(backup.os, "fsync", original_fsync)
    assert backup._write_owner_auth_file(SOURCE_CREDENTIAL) is False
    assert auth_file.read_bytes() == SOURCE_CREDENTIAL


def test_restore_lock_refuses_a_second_writer(tmp_path, monkeypatch, root_owned_file_metadata):
    import fcntl

    auth_file = prepare_owner_auth_target(tmp_path, monkeypatch)
    auth_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = auth_file.parent / backup.RESTORE_LOCK_FILENAME
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(backup.BackupHold, match="already in progress"):
            backup._write_owner_auth_file(SOURCE_CREDENTIAL)
        assert not auth_file.exists()
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_restore_refuses_symlinked_stale_publication_entry(tmp_path, monkeypatch, root_owned_file_metadata):
    auth_file = prepare_owner_auth_target(tmp_path, monkeypatch)
    auth_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    outside = tmp_path / "outside"
    outside.write_bytes(b"do-not-follow")
    stale = auth_file.parent / (backup.RESTORE_TEMP_PREFIX + "c" * 32)
    stale.symlink_to(outside)
    with pytest.raises(backup.BackupHold, match="cannot be opened safely"):
        backup._write_owner_auth_file(SOURCE_CREDENTIAL)
    assert outside.read_bytes() == b"do-not-follow"
    assert stale.is_symlink()
    assert not auth_file.exists()


def test_restore_no_replace_link_wins_race_without_overwriting_new_file(
    tmp_path, monkeypatch, root_owned_file_metadata,
):
    auth_file = prepare_owner_auth_target(tmp_path, monkeypatch)
    original_link = backup.os.link

    def create_racing_target(source, destination, **kwargs):
        auth_file.write_bytes(b"Y" * backup.AUTH_BYTES)
        auth_file.chmod(0o600)
        return original_link(source, destination, **kwargs)

    monkeypatch.setattr(backup.os, "link", create_racing_target)
    with pytest.raises(backup.BackupHold, match="appeared during publication"):
        backup._write_owner_auth_file(SOURCE_CREDENTIAL)
    assert auth_file.read_bytes() == b"Y" * backup.AUTH_BYTES


def test_restore_cleans_orphaned_prepublication_temp_after_crash(tmp_path, monkeypatch, root_owned_file_metadata):
    auth_file = prepare_owner_auth_target(tmp_path, monkeypatch)
    auth_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    stale = auth_file.parent / (backup.RESTORE_TEMP_PREFIX + "a" * 32)
    stale.write_bytes(b"partial-credential")
    stale.chmod(0o600)
    assert backup._write_owner_auth_file(SOURCE_CREDENTIAL) is True
    assert auth_file.read_bytes() == SOURCE_CREDENTIAL
    assert not stale.exists()


def test_restore_cleans_orphaned_postpublication_hardlink_after_crash(
    tmp_path, monkeypatch, root_owned_file_metadata,
):
    auth_file = prepare_owner_auth_target(tmp_path, monkeypatch)
    auth_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    auth_file.write_bytes(SOURCE_CREDENTIAL)
    auth_file.chmod(0o600)
    stale = auth_file.parent / (backup.RESTORE_TEMP_PREFIX + "b" * 32)
    os.link(auth_file, stale)
    assert auth_file.stat().st_nlink == 2
    assert backup._write_owner_auth_file(SOURCE_CREDENTIAL) is False
    assert auth_file.stat().st_nlink == 1
    assert not stale.exists()


def test_restore_refuses_to_repair_legacy_partial_target_in_place(
    tmp_path, monkeypatch, root_owned_file_metadata,
):
    auth_file = prepare_owner_auth_target(tmp_path, monkeypatch)
    auth_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    auth_file.write_bytes(b"partial")
    auth_file.chmod(0o600)
    with pytest.raises(backup.BackupHold, match="metadata is invalid|unavailable or invalid"):
        backup._write_owner_auth_file(SOURCE_CREDENTIAL)
    assert auth_file.read_bytes() == b"partial"


def test_restore_backup_creates_missing_root_only_owner_file(
    tmp_path, monkeypatch, root_owned_file_metadata,
):
    directory = tmp_path / "usb" / "assistx-witness-backup"
    directory.mkdir(parents=True, mode=0o700)
    directory.chmod(0o700)
    target = directory / backup.BACKUP_FILENAME
    auth_file = prepare_owner_auth_target(tmp_path, monkeypatch)
    write_registered_backup(target, backup.encrypt_credential(SOURCE_CREDENTIAL, TEST_PHRASE))
    monkeypatch.setattr(backup, "_check_root", lambda: None)
    monkeypatch.setattr(backup, "_check_host", lambda: None)
    monkeypatch.setattr(backup, "read_physical_preflight", lambda device: deathstar_preflight())
    proof_calls = []
    monkeypatch.setattr(
        backup, "verify_owner_auth_bytes_works",
        lambda secret, env: proof_calls.append((secret, env)),
    )
    monkeypatch.setattr(
        backup, "validate_removable_directory",
        lambda path, serial, uuid, create: {"filesystem": "ext4", "device_bus": "usb"},
    )
    report = backup.restore_owner_auth_backup(target, "serial", "uuid", TEST_PHRASE)
    assert report["status"] == "PASS"
    assert report["restore_test"] == "PASS"
    assert report["owner_auth_set"] is True
    assert report["tpm_authentication"] == "PASS"
    assert report["credential_file_created"] is True
    assert report["credential_publication"].startswith("fsynced same-directory temporary")
    assert report["credential_restore_lock"] == "exclusive flock"
    assert proof_calls[0][0] == SOURCE_CREDENTIAL
    assert proof_calls[0][1]["TPM2TOOLS_TCTI"] == "device:/dev/tpmrm0"
    assert report["secret_contents_recorded"] is False
    assert auth_file.read_bytes() == SOURCE_CREDENTIAL
    assert stat.S_IMODE(auth_file.stat().st_mode) == 0o600


def test_restore_backup_refuses_when_tpm_owner_auth_is_unset(
    tmp_path, monkeypatch, root_owned_file_metadata,
):
    directory = tmp_path / "usb" / "assistx-witness-backup"
    directory.mkdir(parents=True, mode=0o700)
    directory.chmod(0o700)
    target = directory / backup.BACKUP_FILENAME
    auth_file = prepare_owner_auth_target(tmp_path, monkeypatch)
    write_registered_backup(target, backup.encrypt_credential(SOURCE_CREDENTIAL, TEST_PHRASE))
    monkeypatch.setattr(backup, "_check_root", lambda: None)
    monkeypatch.setattr(backup, "_check_host", lambda: None)
    monkeypatch.setattr(backup, "validate_removable_directory", lambda *args, **kwargs: {"filesystem": "ext4"})
    monkeypatch.setattr(backup, "read_physical_preflight", lambda device: deathstar_preflight(owner=False))
    monkeypatch.setattr(
        backup, "verify_owner_auth_bytes_works",
        lambda *args: pytest.fail("must not test or publish a credential when ownerAuthSet is false"),
    )
    with pytest.raises(backup.BackupHold, match="ownerAuthSet is unset"):
        backup.restore_owner_auth_backup(target, "serial", "uuid", TEST_PHRASE)
    assert not auth_file.exists()


def test_restore_backup_proves_tpm_acceptance_before_writing_credential(
    tmp_path, monkeypatch, root_owned_file_metadata,
):
    directory = tmp_path / "usb" / "assistx-witness-backup"
    directory.mkdir(parents=True, mode=0o700)
    directory.chmod(0o700)
    target = directory / backup.BACKUP_FILENAME
    auth_file = prepare_owner_auth_target(tmp_path, monkeypatch)
    write_registered_backup(target, backup.encrypt_credential(SOURCE_CREDENTIAL, TEST_PHRASE))
    monkeypatch.setattr(backup, "_check_root", lambda: None)
    monkeypatch.setattr(backup, "_check_host", lambda: None)
    monkeypatch.setattr(backup, "validate_removable_directory", lambda *args, **kwargs: {"filesystem": "ext4"})
    monkeypatch.setattr(backup, "read_physical_preflight", lambda device: deathstar_preflight())
    monkeypatch.setattr(
        backup, "verify_owner_auth_bytes_works",
        lambda *args: (_ for _ in ()).throw(backup.CeremonyHold("synthetic TPM rejection")),
    )
    with pytest.raises(backup.BackupHold, match="no owner authorization file was created"):
        backup.restore_owner_auth_backup(target, "serial", "uuid", TEST_PHRASE)
    assert not auth_file.exists()


def test_restore_backup_rejects_unqualified_tpm_before_writing_credential(
    tmp_path, monkeypatch, root_owned_file_metadata,
):
    directory = tmp_path / "usb" / "assistx-witness-backup"
    directory.mkdir(parents=True, mode=0o700)
    directory.chmod(0o700)
    target = directory / backup.BACKUP_FILENAME
    auth_file = prepare_owner_auth_target(tmp_path, monkeypatch)
    write_registered_backup(target, backup.encrypt_credential(SOURCE_CREDENTIAL, TEST_PHRASE))
    monkeypatch.setattr(backup, "_check_root", lambda: None)
    monkeypatch.setattr(backup, "_check_host", lambda: None)
    monkeypatch.setattr(backup, "validate_removable_directory", lambda *args, **kwargs: {"filesystem": "ext4"})
    bad_tpm = deathstar_preflight()
    bad_tpm["tpm"]["manufacturer"] = "SWTP"
    monkeypatch.setattr(backup, "read_physical_preflight", lambda device: bad_tpm)
    monkeypatch.setattr(
        backup, "verify_owner_auth_bytes_works",
        lambda *args: pytest.fail("must not prove a credential against an unqualified TPM"),
    )
    with pytest.raises(backup.BackupHold, match="qualified Deathstar TPM preflight failed"):
        backup.restore_owner_auth_backup(target, "serial", "uuid", TEST_PHRASE)
    assert not auth_file.exists()


def test_restore_backup_is_idempotent_for_matching_existing_credential(
    tmp_path, monkeypatch, root_owned_file_metadata,
):
    directory = tmp_path / "usb" / "assistx-witness-backup"
    directory.mkdir(parents=True, mode=0o700)
    directory.chmod(0o700)
    target = directory / backup.BACKUP_FILENAME
    auth_file = prepare_owner_auth_target(tmp_path, monkeypatch)
    write_registered_backup(target, backup.encrypt_credential(SOURCE_CREDENTIAL, TEST_PHRASE))
    auth_file.write_bytes(SOURCE_CREDENTIAL)
    auth_file.chmod(0o600)
    monkeypatch.setattr(backup, "DEFAULT_AUTH_FILE", auth_file)
    monkeypatch.setattr(backup, "_check_root", lambda: None)
    monkeypatch.setattr(backup, "_check_host", lambda: None)
    monkeypatch.setattr(backup, "_check_credential_directory", lambda **kwargs: None)
    monkeypatch.setattr(backup, "validate_removable_directory", lambda *args, **kwargs: {"filesystem": "ext4"})
    monkeypatch.setattr(backup, "read_physical_preflight", lambda device: deathstar_preflight())
    proof_calls = []
    monkeypatch.setattr(backup, "verify_owner_auth_bytes_works", lambda secret, env: proof_calls.append(secret))
    report = backup.restore_owner_auth_backup(target, "serial", "uuid", TEST_PHRASE)
    assert report["status"] == "PASS"
    assert report["credential_file_created"] is False
    assert proof_calls == [SOURCE_CREDENTIAL]
    assert auth_file.read_bytes() == SOURCE_CREDENTIAL


def test_restore_backup_reconciles_crash_after_atomic_link_before_temp_unlink(
    tmp_path, monkeypatch, root_owned_file_metadata,
):
    directory = tmp_path / "usb" / "assistx-witness-backup"
    directory.mkdir(parents=True, mode=0o700)
    directory.chmod(0o700)
    backup_file = directory / backup.BACKUP_FILENAME
    auth_file = prepare_owner_auth_target(tmp_path, monkeypatch)
    write_registered_backup(
        backup_file, backup.encrypt_credential(SOURCE_CREDENTIAL, TEST_PHRASE)
    )
    auth_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    auth_file.write_bytes(SOURCE_CREDENTIAL)
    auth_file.chmod(0o600)
    orphan_link = auth_file.parent / (backup.RESTORE_TEMP_PREFIX + "d" * 32)
    os.link(auth_file, orphan_link)
    assert auth_file.stat().st_nlink == 2

    monkeypatch.setattr(backup, "_check_root", lambda: None)
    monkeypatch.setattr(backup, "_check_host", lambda: None)
    monkeypatch.setattr(
        backup, "validate_removable_directory",
        lambda *args, **kwargs: {"filesystem": "ext4", "device_bus": "usb"},
    )
    monkeypatch.setattr(backup, "read_physical_preflight", lambda device: deathstar_preflight())
    monkeypatch.setattr(backup, "verify_owner_auth_bytes_works", lambda *args: None)

    report = backup.restore_owner_auth_backup(
        backup_file, "serial", "uuid", TEST_PHRASE
    )
    assert report["status"] == "PASS"
    assert report["credential_file_created"] is False
    assert auth_file.stat().st_nlink == 1
    assert not orphan_link.exists()


def test_restore_backup_refuses_to_overwrite_existing_owner_file(
    tmp_path, monkeypatch, root_owned_file_metadata,
):
    directory = tmp_path / "usb" / "assistx-witness-backup"
    directory.mkdir(parents=True, mode=0o700)
    directory.chmod(0o700)
    target = directory / backup.BACKUP_FILENAME
    auth_file = prepare_owner_auth_target(tmp_path, monkeypatch)
    write_registered_backup(target, backup.encrypt_credential(SOURCE_CREDENTIAL, TEST_PHRASE))
    auth_file.write_bytes(b"Y" * backup.AUTH_BYTES)
    auth_file.chmod(0o600)
    monkeypatch.setattr(backup, "DEFAULT_AUTH_FILE", auth_file)
    monkeypatch.setattr(backup, "_check_root", lambda: None)
    monkeypatch.setattr(backup, "_check_host", lambda: None)
    monkeypatch.setattr(backup, "_check_credential_directory", lambda **_: None)
    monkeypatch.setattr(
        backup, "validate_removable_directory",
        lambda path, serial, uuid, create: {"filesystem": "ext4", "device_bus": "usb"},
    )
    monkeypatch.setattr(backup, "read_physical_preflight", lambda device: deathstar_preflight())
    monkeypatch.setattr(backup, "verify_owner_auth_bytes_works", lambda *args: None)
    with pytest.raises(backup.BackupHold, match="already exists; refusing overwrite"):
        backup.restore_owner_auth_backup(target, "serial", "uuid", TEST_PHRASE)
    assert auth_file.read_bytes() == b"Y" * backup.AUTH_BYTES


def test_restore_backup_rejects_wrong_passphrase_before_creating_owner_file(
    tmp_path, monkeypatch, root_owned_file_metadata,
):
    directory = tmp_path / "usb" / "assistx-witness-backup"
    directory.mkdir(parents=True, mode=0o700)
    directory.chmod(0o700)
    target = directory / backup.BACKUP_FILENAME
    auth_file = prepare_owner_auth_target(tmp_path, monkeypatch)
    write_registered_backup(target, backup.encrypt_credential(SOURCE_CREDENTIAL, TEST_PHRASE))
    monkeypatch.setattr(backup, "_check_root", lambda: None)
    monkeypatch.setattr(backup, "_check_host", lambda: None)
    monkeypatch.setattr(backup, "_check_credential_directory", lambda **_: None)
    monkeypatch.setattr(
        backup, "validate_removable_directory",
        lambda path, serial, uuid, create: {"filesystem": "ext4", "device_bus": "usb"},
    )
    with pytest.raises(backup.BackupHold, match="authentication failed"):
        backup.restore_owner_auth_backup(target, "serial", "uuid", "wrong-test-phrase-wrong-test")
    assert not auth_file.exists()




def test_backup_witness_alignment_is_checked_before_removable_media_write(
    tmp_path, monkeypatch, root_owned_file_metadata,
):
    prepare_owner_auth_target(tmp_path, monkeypatch)
    monkeypatch.setattr(backup, "_check_root", lambda: None)
    monkeypatch.setattr(backup, "_check_host", lambda: None)
    monkeypatch.setattr(
        backup, "validate_removable_directory",
        lambda *args, **kwargs: pytest.fail(
            "witness mismatch must be rejected before touching removable media"
        ),
    )
    monkeypatch.setattr(
        backup, "_read_owner_auth",
        lambda: pytest.fail("witness mismatch must be rejected before reading source credential"),
    )

    class StaleWitness:
        def require_local_head(self, records):
            assert records == []
            raise backup.OwnerAuthBackupWitnessHold("synthetic remote head mismatch")

    destination = tmp_path / "usb" / "assistx-witness-backup"
    with pytest.raises(backup.BackupHold, match="not aligned"):
        backup.backup_owner_auth(
            destination, "serial", "uuid", TEST_PHRASE,
            witness=StaleWitness(),
        )
    assert not destination.exists()


def test_backup_generations_are_monotonic_and_old_media_is_rejected(
    tmp_path, monkeypatch, root_owned_file_metadata,
):
    auth_file = prepare_owner_auth_target(tmp_path, monkeypatch)
    monkeypatch.setattr(backup, "_check_root", lambda: None)
    monkeypatch.setattr(backup, "_check_host", lambda: None)
    monkeypatch.setattr(backup, "_read_owner_auth", lambda: SOURCE_CREDENTIAL)
    monkeypatch.setattr(
        backup, "validate_removable_directory",
        lambda path, serial, uuid, create: {
            "filesystem": "ext4", "device_bus": "usb",
            "device_serial": serial, "filesystem_uuid": uuid,
        },
    )
    first_dir = tmp_path / "usb-one" / "assistx-witness-backup"
    second_dir = tmp_path / "usb-two" / "assistx-witness-backup"
    first_dir.mkdir(parents=True, mode=0o700)
    second_dir.mkdir(parents=True, mode=0o700)
    first_dir.chmod(0o700)
    second_dir.chmod(0o700)

    first = backup.backup_owner_auth(first_dir, "serial-one", "uuid-one", TEST_PHRASE)
    second = backup.backup_owner_auth(second_dir, "serial-two", "uuid-two", TEST_PHRASE)
    assert first["backup_generation"] == 1
    assert second["backup_generation"] == 2
    assert first["backup_generation_record_sha256"] != second["backup_generation_record_sha256"]

    with pytest.raises(backup.BackupHold, match="stale backup generation 1"):
        backup.verify_owner_auth_backup(
            first_dir / backup.BACKUP_FILENAME, "serial-one", "uuid-one", TEST_PHRASE
        )
    current = backup.verify_owner_auth_backup(
        second_dir / backup.BACKUP_FILENAME, "serial-two", "uuid-two", TEST_PHRASE
    )
    assert current["backup_generation"] == 2
    assert auth_file.parent.is_dir()


def test_stale_backup_is_rejected_before_any_tpm_operation(
    tmp_path, monkeypatch, root_owned_file_metadata,
):
    prepare_owner_auth_target(tmp_path, monkeypatch)
    monkeypatch.setattr(backup, "_check_root", lambda: None)
    monkeypatch.setattr(backup, "_check_host", lambda: None)
    monkeypatch.setattr(backup, "_read_owner_auth", lambda: SOURCE_CREDENTIAL)
    monkeypatch.setattr(
        backup, "validate_removable_directory",
        lambda *args, **kwargs: {"filesystem": "ext4", "device_bus": "usb"},
    )
    directories = [
        tmp_path / "usb-one" / "assistx-witness-backup",
        tmp_path / "usb-two" / "assistx-witness-backup",
    ]
    for directory in directories:
        directory.mkdir(parents=True, mode=0o700)
        directory.chmod(0o700)
    backup.backup_owner_auth(directories[0], "serial", "uuid", TEST_PHRASE)
    backup.backup_owner_auth(directories[1], "serial", "uuid", TEST_PHRASE)
    monkeypatch.setattr(
        backup, "read_physical_preflight",
        lambda *_: pytest.fail("stale backup must be rejected before TPM access"),
    )
    with pytest.raises(backup.BackupHold, match="stale backup generation 1"):
        backup.restore_owner_auth_backup(
            directories[0] / backup.BACKUP_FILENAME, "serial", "uuid", TEST_PHRASE
        )


def test_restore_rechecks_backup_generation_under_credential_publication_lock(
    tmp_path, monkeypatch, root_owned_file_metadata,
):
    auth_file = prepare_owner_auth_target(tmp_path, monkeypatch)
    backup_dir = tmp_path / "usb-one" / "assistx-witness-backup"
    newer_dir = tmp_path / "usb-two" / "assistx-witness-backup"
    backup_dir.mkdir(parents=True, mode=0o700)
    newer_dir.mkdir(parents=True, mode=0o700)
    backup_dir.chmod(0o700)
    newer_dir.chmod(0o700)
    old_backup = backup_dir / backup.BACKUP_FILENAME
    write_registered_backup(old_backup, backup.encrypt_credential(SOURCE_CREDENTIAL, TEST_PHRASE))

    monkeypatch.setattr(backup, "_check_root", lambda: None)
    monkeypatch.setattr(backup, "_check_host", lambda: None)
    monkeypatch.setattr(
        backup, "validate_removable_directory",
        lambda *args, **kwargs: {"filesystem": "ext4", "device_bus": "usb"},
    )
    monkeypatch.setattr(backup, "read_physical_preflight", lambda device: deathstar_preflight())

    def advance_generation_during_tpm_proof(secret, env):
        newer_file = newer_dir / backup.BACKUP_FILENAME
        write_registered_backup(
            newer_file, backup.encrypt_credential(SOURCE_CREDENTIAL, TEST_PHRASE)
        )

    monkeypatch.setattr(
        backup, "verify_owner_auth_bytes_works", advance_generation_during_tpm_proof
    )
    with pytest.raises(backup.BackupHold, match="stale backup generation 1"):
        backup.restore_owner_auth_backup(old_backup, "serial", "uuid", TEST_PHRASE)
    assert not auth_file.exists()



def test_restore_refuses_media_identity_change_after_tpm_proof(
    tmp_path, monkeypatch, root_owned_file_metadata,
):
    auth_file = prepare_owner_auth_target(tmp_path, monkeypatch)
    backup_dir = tmp_path / "usb-one" / "assistx-witness-backup"
    backup_dir.mkdir(parents=True, mode=0o700)
    backup_dir.chmod(0o700)
    backup_file = backup_dir / backup.BACKUP_FILENAME
    write_registered_backup(
        backup_file, backup.encrypt_credential(SOURCE_CREDENTIAL, TEST_PHRASE)
    )
    first_media = {"filesystem": "ext4", "device_bus": "usb", "device_serial": "serial-1"}
    changed_media = {"filesystem": "ext4", "device_bus": "usb", "device_serial": "serial-2"}
    media_state = {"value": first_media}

    monkeypatch.setattr(backup, "_check_root", lambda: None)
    monkeypatch.setattr(backup, "_check_host", lambda: None)
    monkeypatch.setattr(
        backup, "validate_removable_directory",
        lambda *args, **kwargs: media_state["value"],
    )
    monkeypatch.setattr(backup, "read_physical_preflight", lambda device: deathstar_preflight())

    def swap_media_after_tpm_proof(secret, env):
        media_state["value"] = changed_media

    monkeypatch.setattr(
        backup, "verify_owner_auth_bytes_works", swap_media_after_tpm_proof
    )
    with pytest.raises(backup.BackupHold, match="media identity changed"):
        backup.restore_owner_auth_backup(
            backup_file, "serial", "uuid", TEST_PHRASE
        )
    assert not auth_file.exists()


def test_restore_rechecks_media_after_remote_witness_read_before_publication(
    tmp_path, monkeypatch, root_owned_file_metadata,
):
    auth_file = prepare_owner_auth_target(tmp_path, monkeypatch)
    backup_dir = tmp_path / "usb-one" / "assistx-witness-backup"
    backup_dir.mkdir(parents=True, mode=0o700)
    backup_dir.chmod(0o700)
    backup_file = backup_dir / backup.BACKUP_FILENAME
    write_registered_backup(
        backup_file, backup.encrypt_credential(SOURCE_CREDENTIAL, TEST_PHRASE)
    )
    first_media = {"filesystem": "ext4", "device_bus": "usb", "device_serial": "serial-1"}
    changed_media = {"filesystem": "ext4", "device_bus": "usb", "device_serial": "serial-2"}
    media_state = {"value": first_media}

    monkeypatch.setattr(backup, "_check_root", lambda: None)
    monkeypatch.setattr(backup, "_check_host", lambda: None)
    monkeypatch.setattr(
        backup, "validate_removable_directory",
        lambda *args, **kwargs: media_state["value"],
    )
    monkeypatch.setattr(backup, "read_physical_preflight", lambda device: deathstar_preflight())
    monkeypatch.setattr(backup, "verify_owner_auth_bytes_works", lambda secret, env: None)

    class SwapDuringWitnessRead:
        scope_id = "test-owner-auth"
        epoch = 1

        def __init__(self):
            self.calls = 0

        def require_generation(self, record):
            self.calls += 1
            if self.calls == 2:
                media_state["value"] = changed_media

    witness = SwapDuringWitnessRead()
    with pytest.raises(backup.BackupHold, match="media identity changed"):
        backup.restore_owner_auth_backup(
            backup_file, "serial", "uuid", TEST_PHRASE, witness=witness
        )
    assert witness.calls == 2
    assert not auth_file.exists()


def test_generation_record_refuses_ciphertext_changed_after_restore_test(
    tmp_path, monkeypatch, root_owned_file_metadata,
):
    prepare_owner_auth_target(tmp_path, monkeypatch)
    backup_dir = tmp_path / "usb" / "assistx-witness-backup"
    backup_dir.mkdir(parents=True, mode=0o700)
    backup_dir.chmod(0o700)
    backup_file = backup_dir / backup.BACKUP_FILENAME
    actual_blob = backup.encrypt_credential(SOURCE_CREDENTIAL, TEST_PHRASE)
    restore_tested_blob = backup.encrypt_credential(SOURCE_CREDENTIAL, TEST_PHRASE)
    backup._write_backup_file(backup_file, actual_blob)
    with pytest.raises(backup.BackupHold, match="changed after its successful restore-test"):
        backup._record_backup_generation(
            backup_file, "serial", "uuid",
            backup.hashlib.sha256(restore_tested_blob).hexdigest(),
        )
    assert not list(backup.DEFAULT_AUTH_FILE.parent.glob(
        backup.BACKUP_GENERATION_PREFIX + "*.json"
    ))



def test_generation_record_fsync_failure_never_exposes_final_name(
    tmp_path, monkeypatch, root_owned_file_metadata,
):
    prepare_owner_auth_target(tmp_path, monkeypatch)
    backup_dir = tmp_path / "usb" / "assistx-witness-backup"
    backup_dir.mkdir(parents=True, mode=0o700)
    backup_dir.chmod(0o700)
    backup_file = backup_dir / backup.BACKUP_FILENAME
    blob = backup.encrypt_credential(SOURCE_CREDENTIAL, TEST_PHRASE)
    backup._write_backup_file(backup_file, blob)
    original_fsync = backup.os.fsync

    def fail_staging_fsync(fd):
        info = backup.os.fstat(fd)
        if stat.S_ISREG(info.st_mode) and 0 < info.st_size <= backup.BACKUP_GENERATION_MAX_BYTES:
            raise OSError("simulated power failure before generation record publication")
        return original_fsync(fd)

    monkeypatch.setattr(backup.os, "fsync", fail_staging_fsync)
    with pytest.raises(backup.BackupHold, match="cannot durably publish backup-generation evidence"):
        backup._record_backup_generation(
            backup_file, "serial", "uuid", backup.hashlib.sha256(blob).hexdigest()
        )
    assert not list(backup.DEFAULT_AUTH_FILE.parent.glob(
        backup.BACKUP_GENERATION_PREFIX + "*.json"
    ))
    assert not list(backup.DEFAULT_AUTH_FILE.parent.glob(
        backup.BACKUP_GENERATION_TEMP_PREFIX + "*"
    ))


def test_generation_record_reconciles_crash_after_atomic_link_before_temp_cleanup(
    tmp_path, monkeypatch, root_owned_file_metadata,
):
    prepare_owner_auth_target(tmp_path, monkeypatch)
    backup_dir = tmp_path / "usb" / "assistx-witness-backup"
    backup_dir.mkdir(parents=True, mode=0o700)
    backup_dir.chmod(0o700)
    backup_file = backup_dir / backup.BACKUP_FILENAME
    blob = backup.encrypt_credential(SOURCE_CREDENTIAL, TEST_PHRASE)
    backup._write_backup_file(backup_file, blob)
    original_unlink = backup.os.unlink

    def fail_generation_temp_unlink(path, *args, **kwargs):
        if isinstance(path, str) and path.startswith(backup.BACKUP_GENERATION_TEMP_PREFIX):
            raise OSError("simulated termination before staging-link cleanup")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(backup.os, "unlink", fail_generation_temp_unlink)
    with pytest.raises(backup.BackupHold, match="cannot durably publish backup-generation evidence"):
        backup._record_backup_generation(
            backup_file, "serial", "uuid", backup.hashlib.sha256(blob).hexdigest()
        )
    monkeypatch.setattr(backup.os, "unlink", original_unlink)

    # The final record was linked only after its contents were fsynced and
    # read back. Recovery removes the recognized extra hard link and verifies
    # the complete immutable record.
    record = backup._require_current_backup_generation(
        backup_file.read_bytes(), "serial", "uuid"
    )
    assert record["generation"] == 1
    assert not list(backup.DEFAULT_AUTH_FILE.parent.glob(
        backup.BACKUP_GENERATION_TEMP_PREFIX + "*"
    ))
    assert record["backup_sha256"] == backup.hashlib.sha256(blob).hexdigest()



def test_backup_generation_journal_fails_closed_on_record_tampering(
    tmp_path, monkeypatch, root_owned_file_metadata,
):
    prepare_owner_auth_target(tmp_path, monkeypatch)
    backup_dir = tmp_path / "usb" / "assistx-witness-backup"
    backup_dir.mkdir(parents=True, mode=0o700)
    backup_dir.chmod(0o700)
    backup_file = backup_dir / backup.BACKUP_FILENAME
    write_registered_backup(
        backup_file, backup.encrypt_credential(SOURCE_CREDENTIAL, TEST_PHRASE)
    )
    record = backup.DEFAULT_AUTH_FILE.parent / (
        backup.BACKUP_GENERATION_PREFIX + f"{1:020d}" + ".json"
    )
    changed = json.loads(record.read_text())
    changed["backup_sha256"] = "f" * 64
    record.write_text(json.dumps(changed, sort_keys=True, separators=(",", ":")))
    with pytest.raises(backup.BackupHold, match="digest is invalid"):
        backup._require_current_backup_generation(
            backup_file.read_bytes(), "serial", "uuid"
        )




def test_verify_holds_generation_lock_across_local_and_remote_head_checks(
    tmp_path, monkeypatch,
):
    monkeypatch.setattr(backup, "_check_root", lambda: None)
    monkeypatch.setattr(backup, "_check_host", lambda: None)
    monkeypatch.setattr(
        backup, "validate_removable_directory",
        lambda *args, **kwargs: {"filesystem": "ext4", "device_bus": "usb"},
    )
    monkeypatch.setattr(backup, "_read_owner_auth", lambda: SOURCE_CREDENTIAL)
    monkeypatch.setattr(backup, "_read_backup_file", lambda path, **kwargs: b"encrypted-backup")
    monkeypatch.setattr(
        backup, "decrypt_credential",
        lambda blob, passphrase: SOURCE_CREDENTIAL,
    )
    lock_state = {"held": False}
    events = []
    record = {"generation": 3, "record_sha256": "c" * 64}

    def open_lock():
        assert not lock_state["held"]
        lock_state["held"] = True
        events.append("lock")
        return 10, 11

    def close_lock(directory_fd, lock_fd):
        assert lock_state["held"]
        events.append("unlock")
        lock_state["held"] = False

    def current_at(directory_fd, blob, serial, uuid):
        assert lock_state["held"]
        events.append("local-head")
        return record

    def witness_check(witness, current_record):
        assert lock_state["held"]
        assert current_record is record
        events.append("remote-head")

    monkeypatch.setattr(backup, "_open_backup_generation_lock", open_lock)
    monkeypatch.setattr(backup, "_close_backup_generation_lock", close_lock)
    monkeypatch.setattr(
        backup, "_require_current_backup_generation_at", current_at
    )
    monkeypatch.setattr(backup, "_require_witness_generation", witness_check)

    witness = SimpleNamespace(scope_id="test-owner-auth", epoch=1)
    report = backup.verify_owner_auth_backup(
        tmp_path / backup.BACKUP_FILENAME,
        "serial", "uuid", TEST_PHRASE, witness=witness,
    )
    assert report["status"] == "PASS"
    assert report["backup_generation"] == 3
    assert events == ["lock", "local-head", "remote-head", "unlock"]
    assert lock_state["held"] is False



def test_anchor_cli_requires_exact_confirmation_before_passphrase_prompt(
    monkeypatch, capsys,
):
    monkeypatch.setattr(backup, "_check_root", lambda: None)
    monkeypatch.setattr(backup, "_check_host", lambda: None)
    monkeypatch.setattr(
        backup, "load_owner_auth_backup_witness",
        lambda *args, **kwargs: object(),
    )
    monkeypatch.setattr(
        backup, "_prompt_passphrase",
        lambda **_: pytest.fail("anchor confirmation must precede passphrase prompt"),
    )
    rc = backup.main([
        "anchor",
        "--backup-file", "/media/backup/deathstar-owner-auth.gpg",
        "--expected-device-serial", "serial",
        "--expected-filesystem-uuid", "uuid",
        "--witness-config", "/etc/assistx-witness/owner-auth-backup-witness.json",
        "--confirm-witness-anchor", "not-the-confirmation",
    ])
    assert rc == 2
    assert "explicit TPM witness-anchor confirmation" in capsys.readouterr().out


def test_backup_file_reader_rejects_symlink(tmp_path):
    target = tmp_path / "target"
    target.write_bytes(backup.encrypt_credential(SOURCE_CREDENTIAL, TEST_PHRASE))
    link = tmp_path / "backup.enc"
    link.symlink_to(target)
    with pytest.raises(backup.BackupHold, match="symlink-free"):
        backup._read_backup_file(link)


def test_backup_file_reader_rejects_fifo_without_blocking(tmp_path):
    fifo = tmp_path / backup.BACKUP_FILENAME
    os.mkfifo(fifo, 0o600)
    with pytest.raises(backup.BackupHold, match="regular file"):
        backup._read_backup_file(fifo)


def test_backup_directory_rejects_nested_mount_on_another_filesystem(
    tmp_path, monkeypatch,
):
    parent = tmp_path / "usb"
    parent.mkdir()
    directory = parent / "assistx-witness-backup"
    directory.mkdir(mode=0o700)
    directory.chmod(0o700)
    mount = {"filesystems": [{
        "source": "/dev/sdd1", "fstype": "ext4",
        "options": "ro,relatime,norecovery", "target": str(parent),
    }]}

    def fake(argv):
        if argv[0] == "findmnt":
            return json.dumps(mount)
        if argv[0] == "blkid":
            return "expected-uuid"
        if argv[0] == "lsblk":
            return "sdd"
        if argv[0] == "udevadm":
            return "ID_BUS=usb\nID_SERIAL=expected-drive"
        raise AssertionError(argv)

    monkeypatch.setattr(backup, "_run_capture", fake)
    original_stat = backup.os.stat

    def fake_stat(path, *args, **kwargs):
        if str(path) == "/dev/sdd1":
            return SimpleNamespace(st_mode=stat.S_IFBLK, st_dev=1)
        if Path(path) == directory:
            info = original_stat(path, *args, **kwargs)
            return SimpleNamespace(
                st_mode=info.st_mode, st_dev=info.st_dev + 1,
                st_uid=info.st_uid, st_gid=info.st_gid,
                st_nlink=info.st_nlink, st_size=info.st_size,
                st_ino=info.st_ino,
            )
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(backup.os, "stat", fake_stat)
    original_lstat = Path.lstat

    def fake_lstat(path, *args, **kwargs):
        info = original_lstat(path, *args, **kwargs)
        if path == directory:
            return SimpleNamespace(
                st_mode=info.st_mode, st_uid=0, st_gid=0,
                st_nlink=info.st_nlink, st_size=info.st_size,
            )
        return info

    monkeypatch.setattr(Path, "lstat", fake_lstat)
    with pytest.raises(backup.BackupHold, match="nested mount"):
        backup.validate_removable_directory(
            directory, "expected-drive", "expected-uuid", create=False
        )


def test_backup_write_stays_on_pinned_media_after_mountpoint_swap(
    tmp_path, monkeypatch, root_owned_file_metadata,
):
    directory = tmp_path / "usb" / "assistx-witness-backup"
    directory.mkdir(parents=True, mode=0o700)
    displaced = directory.with_name("assistx-witness-backup.displaced")
    backup_file = directory / backup.BACKUP_FILENAME
    media = {"filesystem": "ext4", "device_bus": "usb", "device_serial": "serial"}
    monkeypatch.setattr(backup, "validate_removable_directory", lambda *args, **kwargs: media)
    monkeypatch.setattr(backup.os, "fchown", lambda *args: None)

    directory_fd, pinned_media = backup._open_backup_media_directory(
        directory, "serial", "uuid", expected_media=media
    )
    try:
        directory.rename(displaced)
        directory.mkdir(mode=0o700)
        backup._write_backup_file(
            backup_file, b"synthetic-encrypted-backup", directory_fd=directory_fd
        )
        assert (displaced / backup.BACKUP_FILENAME).read_bytes() == b"synthetic-encrypted-backup"
        assert not backup_file.exists()
        with pytest.raises(backup.BackupHold, match="mount identity changed"):
            backup._revalidate_backup_media_and_read(
                backup_file, "serial", "uuid",
                expected_media=pinned_media,
                directory_fd=directory_fd,
            )
    finally:
        os.close(directory_fd)


def test_media_revalidation_detects_backup_directory_replacement(tmp_path, monkeypatch):
    directory = tmp_path / "usb" / "assistx-witness-backup"
    directory.mkdir(parents=True, mode=0o700)
    backup_file = directory / backup.BACKUP_FILENAME
    displaced = directory.with_name("assistx-witness-backup.displaced")
    media = {"filesystem": "ext4", "device_bus": "usb", "device_serial": "serial"}
    calls = []

    def replace_mountpoint(path, serial, uuid, *, create):
        calls.append((path, serial, uuid, create))
        assert create is False
        directory.rename(displaced)
        directory.mkdir(mode=0o700)
        return media

    monkeypatch.setattr(backup, "validate_removable_directory", replace_mountpoint)
    with pytest.raises(backup.BackupHold, match="mount identity changed"):
        backup._revalidate_backup_media_and_read(
            backup_file, "serial", "uuid"
        )
    assert len(calls) == 1
    assert displaced.is_dir()
    assert directory.is_dir()



def test_restore_revalidates_pinned_media_after_staging_before_credential_link(
    tmp_path, monkeypatch, root_owned_file_metadata,
):
    auth_file = prepare_owner_auth_target(tmp_path, monkeypatch)
    backup_dir = tmp_path / "usb" / "assistx-witness-backup"
    backup_dir.mkdir(parents=True, mode=0o700)
    backup_dir.chmod(0o700)
    backup_file = backup_dir / backup.BACKUP_FILENAME
    write_registered_backup(
        backup_file,
        backup.encrypt_credential(SOURCE_CREDENTIAL, TEST_PHRASE),
    )
    displaced = backup_dir.with_name("assistx-witness-backup.displaced")
    media = {
        "filesystem": "ext4",
        "device_bus": "usb",
        "device_serial": "serial",
    }

    monkeypatch.setattr(backup, "_check_root", lambda: None)
    monkeypatch.setattr(backup, "_check_host", lambda: None)
    monkeypatch.setattr(
        backup, "validate_removable_directory",
        lambda *args, **kwargs: media,
    )
    monkeypatch.setattr(
        backup, "read_physical_preflight",
        lambda device: deathstar_preflight(),
    )
    monkeypatch.setattr(
        backup, "verify_owner_auth_bytes_works",
        lambda secret, env: None,
    )

    original_fsync = backup.os.fsync
    replaced = {"value": False}

    def replace_media_after_staging_fsync(fd):
        info = backup.os.fstat(fd)
        if (
            stat.S_ISREG(info.st_mode)
            and info.st_size == backup.AUTH_BYTES
            and not replaced["value"]
        ):
            backup_dir.rename(displaced)
            backup_dir.mkdir(mode=0o700)
            replaced["value"] = True
        return original_fsync(fd)

    monkeypatch.setattr(backup.os, "fsync", replace_media_after_staging_fsync)

    with pytest.raises(backup.BackupHold, match="mount identity changed"):
        backup.restore_owner_auth_backup(
            backup_file, "serial", "uuid", TEST_PHRASE
        )

    assert replaced["value"]
    assert not auth_file.exists()
    assert not list(auth_file.parent.glob(
        backup.RESTORE_TEMP_PREFIX + "[0-9a-f]" * 32
    ))
    assert (displaced / backup.BACKUP_FILENAME).is_file()



def test_backup_directory_binding_rejects_same_inode_on_replaced_mount(
    tmp_path, monkeypatch,
):
    directory = tmp_path / "usb" / "assistx-witness-backup"
    directory.mkdir(parents=True, mode=0o700)
    pinned_fd = os.open(
        directory,
        os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW,
    )
    try:
        actual_mount_id = backup._mount_id_for_fd(pinned_fd)

        def changed_mount_id(fd):
            return actual_mount_id if fd == pinned_fd else actual_mount_id + 1

        monkeypatch.setattr(backup, "_mount_id_for_fd", changed_mount_id)
        with pytest.raises(backup.BackupHold, match="mount identity changed"):
            backup._verify_backup_directory_binding(directory, pinned_fd)
    finally:
        os.close(pinned_fd)



def test_backup_directory_rejects_wrong_media_before_creating_directory(tmp_path, monkeypatch):
    parent = tmp_path / "not-a-mount"
    parent.mkdir()
    target = parent / "assistx-witness-backup"
    mount = {
        "filesystems": [{
            "source": "/dev/sdd1", "fstype": "ext4",
            "options": "ro,relatime", "target": str(parent),
        }]
    }
    monkeypatch.setattr(backup, "_run_capture", lambda argv: json.dumps(mount))
    with pytest.raises(backup.BackupHold, match="writable ext4"):
        backup.validate_removable_directory(target, "serial", "uuid", create=True)
    assert not target.exists()


def test_backup_directory_rejects_wrong_usb_serial_before_create(tmp_path, monkeypatch):
    parent = tmp_path / "mnt"
    parent.mkdir()
    target = parent / "assistx-witness-backup"
    calls = []

    def fake(argv):
        calls.append(argv)
        if argv[0] == "findmnt":
            return json.dumps({"filesystems": [{
                "source": "/dev/sdd1", "fstype": "ext4",
                "options": "rw,relatime", "target": str(parent),
            }]})
        if argv[0] == "blkid":
            return "expected-uuid"
        if argv[0] == "lsblk":
            return "sdd"
        if argv[0] == "udevadm":
            return "ID_BUS=usb\nID_SERIAL=other-drive"
        raise AssertionError(argv)

    monkeypatch.setattr(backup, "_run_capture", fake)
    original_stat = backup.os.stat

    def fake_stat(path, *args, **kwargs):
        if str(path) == "/dev/sdd1":
            return SimpleNamespace(st_mode=stat.S_IFBLK, st_dev=1)
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(backup.os, "stat", fake_stat)
    with pytest.raises(backup.BackupHold, match="not the explicitly confirmed USB device"):
        backup.validate_removable_directory(target, "expected-drive", "expected-uuid", create=True)
    assert not target.exists()


def test_read_only_removable_media_is_accepted_for_verify_and_restore(tmp_path, monkeypatch):
    parent = tmp_path / "usb"
    parent.mkdir()
    directory = parent / "assistx-witness-backup"
    directory.mkdir(mode=0o700)
    directory.chmod(0o700)
    mount = {"filesystems": [{
        "source": "/dev/sdd1", "fstype": "ext4",
        "options": "ro,relatime,norecovery", "target": str(parent),
    }]}

    def fake(argv):
        if argv[0] == "findmnt":
            return json.dumps(mount)
        if argv[0] == "blkid":
            return "expected-uuid"
        if argv[0] == "lsblk":
            return "sdd"
        if argv[0] == "udevadm":
            return "ID_BUS=usb\nID_SERIAL=expected-drive"
        raise AssertionError(argv)

    monkeypatch.setattr(backup, "_run_capture", fake)
    original_stat = backup.os.stat

    def fake_stat(path, *args, **kwargs):
        if str(path) == "/dev/sdd1":
            return SimpleNamespace(st_mode=stat.S_IFBLK, st_dev=1)
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(backup.os, "stat", fake_stat)
    original_lstat = Path.lstat

    def fake_lstat(path, *args, **kwargs):
        info = original_lstat(path, *args, **kwargs)
        if path == directory:
            return SimpleNamespace(
                st_mode=info.st_mode, st_uid=0, st_gid=0,
                st_nlink=info.st_nlink, st_size=info.st_size,
            )
        return info

    monkeypatch.setattr(Path, "lstat", fake_lstat)
    result = backup.validate_removable_directory(
        directory, "expected-drive", "expected-uuid", create=False
    )
    assert result["mount_read_write"] is False
    assert result["filesystem_uuid"] == "expected-uuid"


def test_backup_directory_requires_expected_usb_identity():
    with pytest.raises(backup.BackupHold, match="serial and filesystem UUID"):
        backup.validate_removable_directory(Path("/tmp/backup"), "", "", create=True)


def test_restore_confirmation_is_required(monkeypatch, capsys):
    monkeypatch.setattr(backup, "_check_root", lambda: None)
    monkeypatch.setattr(backup, "_check_host", lambda: None)
    monkeypatch.setattr(
        backup, "restore_owner_auth_backup",
        lambda *args: pytest.fail("restore must not run without exact confirmation"),
    )
    rc = backup.main([
        "restore", "--backup-file", "/mnt/usb/" + backup.BACKUP_FILENAME,
        "--expected-device-serial", "serial",
        "--expected-filesystem-uuid", "uuid",
        "--confirm-restore-owner-auth", "wrong",
    ])
    assert rc == 2
    assert '"status": "HOLD"' in capsys.readouterr().out


def test_backup_confirmation_is_required(monkeypatch, capsys):
    monkeypatch.setattr(backup, "_check_root", lambda: None)
    monkeypatch.setattr(backup, "_check_host", lambda: None)
    monkeypatch.setattr(backup, "backup_owner_auth", lambda *args: pytest.fail("must not write without confirmation"))
    rc = backup.main([
        "backup", "--directory", "/mnt/usb/assistx-witness-backup",
        "--expected-device-serial", "serial",
        "--expected-filesystem-uuid", "uuid",
        "--confirm-removable-backup", "wrong",
    ])
    assert rc == 2
    assert '"status": "HOLD"' in capsys.readouterr().out


def test_restore_rechecks_remote_witness_under_credential_publication_lock(
    tmp_path, monkeypatch, root_owned_file_metadata,
):
    auth_file = prepare_owner_auth_target(tmp_path, monkeypatch)
    backup_dir = tmp_path / "usb" / "assistx-witness-backup"
    backup_dir.mkdir(parents=True, mode=0o700)
    backup_dir.chmod(0o700)
    backup_file = backup_dir / backup.BACKUP_FILENAME
    write_registered_backup(
        backup_file,
        backup.encrypt_credential(SOURCE_CREDENTIAL, TEST_PHRASE),
    )

    monkeypatch.setattr(backup, "_check_root", lambda: None)
    monkeypatch.setattr(backup, "_check_host", lambda: None)
    monkeypatch.setattr(
        backup,
        "validate_removable_directory",
        lambda *args, **kwargs: {"filesystem": "ext4", "device_bus": "usb"},
    )
    monkeypatch.setattr(
        backup, "read_physical_preflight", lambda device: deathstar_preflight()
    )
    monkeypatch.setattr(
        backup, "verify_owner_auth_bytes_works", lambda secret, env: None
    )

    original_flock = backup.fcntl.flock
    held_locks = set()
    witness_checks = []

    def track_flock(fd, operation):
        result = original_flock(fd, operation)
        if operation & backup.fcntl.LOCK_EX:
            held_locks.add(fd)
        elif operation & backup.fcntl.LOCK_UN:
            held_locks.discard(fd)
        return result

    def witness_check(witness, record):
        assert held_locks, "witness must be checked while the generation/publication lock is held"
        witness_checks.append(record["generation"])
        if len(witness_checks) == 3:
            raise backup.BackupHold("remote witness head changed before publication")

    monkeypatch.setattr(backup.fcntl, "flock", track_flock)
    monkeypatch.setattr(backup, "_require_witness_generation", witness_check)
    witness = SimpleNamespace(scope_id="owner-auth-backup-deathstar", epoch=1)

    with pytest.raises(backup.BackupHold, match="remote witness head changed"):
        backup.restore_owner_auth_backup(
            backup_file, "serial", "uuid", TEST_PHRASE, witness=witness
        )

    # Initial restore qualification, locked pre-stage recheck, and the
    # final post-fsync/pre-link witness recheck must all run under the lock.
    assert witness_checks == [1, 1, 1]
    assert not auth_file.exists()
    assert not list(auth_file.parent.glob(backup.RESTORE_TEMP_PREFIX + "[0-9a-f]" * 32))
    assert not held_locks