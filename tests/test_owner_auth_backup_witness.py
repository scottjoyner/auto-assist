"""Tests for TPM-anchored owner-auth backup-generation witness behavior."""

import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "src"))

from assistx.owner_auth_backup_witness import (
    ZERO_DIGEST,
    OwnerAuthBackupWitness,
    OwnerAuthBackupWitnessHold,
    build_identity_sha256,
)

IDENTITY = "a" * 64


def _pretend_root_owned_directory_chain(monkeypatch):
    original_lstat = Path.lstat

    def root_owned_lstat(path):
        info = original_lstat(path)
        if stat.S_ISDIR(info.st_mode):
            return SimpleNamespace(
                st_mode=info.st_mode,
                st_uid=0,
                st_gid=0,
                st_nlink=info.st_nlink,
                st_size=info.st_size,
            )
        return info

    monkeypatch.setattr(Path, "lstat", root_owned_lstat)


def _pretend_root_owned_files(monkeypatch, module):
    original_fstat = module.os.fstat

    def root_owned_fstat(fd):
        info = original_fstat(fd)
        return SimpleNamespace(
            st_mode=info.st_mode,
            st_uid=0,
            st_gid=0,
            st_nlink=info.st_nlink,
            st_size=info.st_size,
        )

    monkeypatch.setattr(module.os, "fstat", root_owned_fstat)



class FakeBinding:
    def __init__(self, *, tpm_anchor=True):
        self.require_tpm_anchor = tpm_anchor
        self.checkpoint_id = "owner-auth-backup-deathstar"
        self.epoch = 1
        self.head = None
        self.fail_after_commit = False
        self.fail_without_commit = False

    def identity(self):
        return {
            "checkpoint_id": self.checkpoint_id,
            "epoch": self.epoch,
            "key_sha256": "b" * 64,
            "tpm_anchor": self.require_tpm_anchor,
        }

    def read(self, identity_sha256):
        assert identity_sha256 == IDENTITY
        return self.head

    def advance(self, identity_sha256, expected, proposed):
        assert identity_sha256 == IDENTITY
        if self.head != expected:
            raise ValueError("witness CAS expected head mismatch")
        if self.fail_without_commit:
            raise OSError("witness unavailable before commit")
        self.head = proposed
        if self.fail_after_commit:
            raise OSError("response lost after remote commit")


def make_witness(binding=None):
    return OwnerAuthBackupWitness(
        binding=binding or FakeBinding(),
        identity_sha256=IDENTITY,
        scope_id="owner-auth-backup-deathstar",
        epoch=1,
    )


def generation(number, previous, digest):
    return {
        "generation": number,
        "previous_record_sha256": previous,
        "record_sha256": digest,
    }


def test_identity_digest_is_stable_and_binds_scope_and_host():
    args = {
        "host": "deathstar-XPS-8920",
        "generation_schema": "assistx.owner-auth-backup-generation.v1",
        "backup_filename": "deathstar-owner-auth.gpg",
        "credential_bytes": 32,
        "scope_id": "owner-auth-backup-deathstar",
        "epoch": 1,
    }
    first = build_identity_sha256(**args)
    assert first == build_identity_sha256(**args)
    assert first != build_identity_sha256(**{**args, "host": "x1-370"})
    assert first != build_identity_sha256(**{**args, "epoch": 2})


def test_identity_digest_rejects_invalid_scope_and_epoch():
    with pytest.raises(OwnerAuthBackupWitnessHold, match="identity"):
        build_identity_sha256(
            host="deathstar",
            generation_schema="v1",
            backup_filename="backup.gpg",
            credential_bytes=32,
            scope_id="../bad",
            epoch=1,
        )
    with pytest.raises(OwnerAuthBackupWitnessHold, match="identity"):
        build_identity_sha256(
            host="deathstar",
            generation_schema="v1",
            backup_filename="backup.gpg",
            credential_bytes=32,
            scope_id="owner-auth-backup",
            epoch=True,
        )


def test_binding_requires_tpm_anchor_and_exact_scope():
    with pytest.raises(OwnerAuthBackupWitnessHold, match="TPM-anchored"):
        make_witness(FakeBinding(tpm_anchor=False))
    wrong_scope = FakeBinding()
    wrong_scope.checkpoint_id = "different-scope"
    with pytest.raises(OwnerAuthBackupWitnessHold, match="scope"):
        make_witness(wrong_scope)


def test_first_generation_is_anchored_with_genesis_predecessor():
    binding = FakeBinding()
    witness = make_witness(binding)
    record = generation(1, ZERO_DIGEST, "c" * 64)
    assert witness.advance_generation(record) == "anchored"
    assert binding.head == {"sequence": 1, "checksum": "c" * 64}
    assert witness.require_generation(record) == binding.head


def test_second_generation_requires_exact_predecessor_and_advances_contiguously():
    binding = FakeBinding()
    witness = make_witness(binding)
    first = generation(1, ZERO_DIGEST, "c" * 64)
    second = generation(2, "c" * 64, "d" * 64)
    assert witness.advance_generation(first) == "anchored"
    assert witness.advance_generation(second) == "anchored"
    assert binding.head == {"sequence": 2, "checksum": "d" * 64}


def test_generation_advance_is_idempotent_after_lost_response():
    binding = FakeBinding()
    binding.fail_after_commit = True
    witness = make_witness(binding)
    record = generation(1, ZERO_DIGEST, "c" * 64)
    assert witness.advance_generation(record) == "anchored_after_ambiguous_response"
    assert witness.advance_generation(record) == "already_anchored"




@pytest.mark.parametrize(
    ("crash_point", "exit_code", "expected_status"),
    [
        ("before", 71, "anchored"),
        ("after", 72, "already_anchored"),
    ],
)
def test_generation_advance_recovers_after_real_process_exit_around_remote_cas(
    tmp_path, crash_point, exit_code, expected_status,
):
    head_path = tmp_path / "remote-witness-head.json"
    record = generation(1, ZERO_DIGEST, "c" * 64)
    source_root = Path(__file__).resolve().parents[1] / "src"
    child = r'''
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[4])
from assistx.owner_auth_backup_witness import OwnerAuthBackupWitness

head_path = Path(sys.argv[1])
crash_point = sys.argv[2]
record = json.loads(sys.argv[3])

class PersistentBinding:
    require_tpm_anchor = True

    def identity(self):
        return {
            "checkpoint_id": "owner-auth-backup-deathstar",
            "epoch": 1,
            "key_sha256": "b" * 64,
            "tpm_anchor": True,
        }

    def read(self, identity_sha256):
        assert identity_sha256 == "a" * 64
        if not head_path.exists():
            return None
        return json.loads(head_path.read_text(encoding="ascii"))

    def advance(self, identity_sha256, expected, proposed):
        if self.read(identity_sha256) != expected:
            raise ValueError("persistent witness CAS conflict")
        if crash_point == "before":
            os._exit(71)
        temporary = head_path.with_name(head_path.name + ".next")
        fd = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC,
            0o600,
        )
        try:
            payload = json.dumps(
                proposed, sort_keys=True, separators=(",", ":")
            ).encode("ascii")
            os.write(fd, payload)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temporary, head_path)
        directory_fd = os.open(
            head_path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
        )
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        if crash_point == "after":
            os._exit(72)

binding = PersistentBinding()
witness = OwnerAuthBackupWitness(
    binding=binding,
    identity_sha256="a" * 64,
    scope_id="owner-auth-backup-deathstar",
    epoch=1,
)
witness.advance_generation(record)
'''
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            child,
            str(head_path),
            crash_point,
            json.dumps(record, sort_keys=True),
            str(source_root),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == exit_code, completed.stderr

    class RestartBinding:
        require_tpm_anchor = True

        def identity(self):
            return {
                "checkpoint_id": "owner-auth-backup-deathstar",
                "epoch": 1,
                "key_sha256": "b" * 64,
                "tpm_anchor": True,
            }

        def read(self, identity_sha256):
            assert identity_sha256 == "a" * 64
            if not head_path.exists():
                return None
            return json.loads(head_path.read_text(encoding="ascii"))

        def advance(self, identity_sha256, expected, proposed):
            if self.read(identity_sha256) != expected:
                raise ValueError("persistent witness CAS conflict")
            head_path.write_text(
                json.dumps(proposed, sort_keys=True, separators=(",", ":")),
                encoding="ascii",
            )

    binding = RestartBinding()
    witness = make_witness(binding)
    assert witness.advance_generation(record) == expected_status
    assert binding.read(IDENTITY) == {
        "sequence": 1,
        "checksum": "c" * 64,
    }

def test_generation_advance_holds_when_cas_did_not_commit():
    binding = FakeBinding()
    binding.fail_without_commit = True
    witness = make_witness(binding)
    record = generation(1, ZERO_DIGEST, "c" * 64)
    with pytest.raises(OwnerAuthBackupWitnessHold, match="did not commit"):
        witness.advance_generation(record)
    assert binding.head is None


def test_generation_advance_rejects_remote_rollback_or_wrong_predecessor():
    binding = FakeBinding()
    binding.head = {"sequence": 1, "checksum": "f" * 64}
    witness = make_witness(binding)
    record = generation(2, "c" * 64, "d" * 64)
    with pytest.raises(OwnerAuthBackupWitnessHold, match="predecessor"):
        witness.advance_generation(record)


def test_generation_advance_rejects_invalid_genesis_digest():
    witness = make_witness()
    record = generation(1, "e" * 64, "c" * 64)
    with pytest.raises(OwnerAuthBackupWitnessHold, match="predecessor"):
        witness.advance_generation(record)


def test_local_history_must_match_independent_witness_head():
    binding = FakeBinding()
    witness = make_witness(binding)
    record = generation(1, ZERO_DIGEST, "c" * 64)
    with pytest.raises(OwnerAuthBackupWitnessHold, match="does not match"):
        witness.require_local_head([record])
    assert witness.advance_generation(record) == "anchored"
    assert witness.require_local_head([record]) == binding.head


def test_witness_read_failure_is_fail_closed():
    class Unavailable(FakeBinding):
        def read(self, identity_sha256):
            raise OSError("offline")

    witness = make_witness(Unavailable())
    with pytest.raises(OwnerAuthBackupWitnessHold, match="read failed"):
        witness.require_head(None)


def test_root_file_reader_rejects_symlink_and_group_writable_file(tmp_path, monkeypatch):
    import assistx.owner_auth_backup_witness as witness_module
    from assistx.owner_auth_backup_witness import _read_root_file

    _pretend_root_owned_directory_chain(monkeypatch)
    _pretend_root_owned_files(monkeypatch, witness_module)
    target = tmp_path / "target"
    target.write_bytes(b"trusted")
    link = tmp_path / "link"
    link.symlink_to(target)
    with pytest.raises(OwnerAuthBackupWitnessHold, match="symlink-free"):
        _read_root_file(link, label="test", maximum_bytes=32)

    target.chmod(0o620)
    with pytest.raises(OwnerAuthBackupWitnessHold, match="metadata is unsafe"):
        _read_root_file(target, label="test", maximum_bytes=32)



def test_root_directory_chain_accepts_sticky_ancestor_owned_by_untrusted_user(
    tmp_path, monkeypatch,
):
    import assistx.owner_auth_backup_witness as witness_module

    _pretend_root_owned_directory_chain(monkeypatch)
    original_lstat = Path.lstat

    def sticky_untrusted_lstat(path):
        info = original_lstat(path)
        if path == tmp_path:
            return SimpleNamespace(
                st_mode=stat.S_IFDIR | 0o1777,
                st_uid=65534,
                st_gid=65534,
                st_nlink=info.st_nlink,
                st_size=info.st_size,
            )
        return info

    monkeypatch.setattr(Path, "lstat", sticky_untrusted_lstat)
    child = tmp_path / "root-owned-child"
    child.mkdir(mode=0o700)
    witness_module._validate_root_directory_chain(
        child, label="test witness configuration"
    )


def test_root_file_reader_rejects_group_writable_parent_directory(
    tmp_path, monkeypatch,
):
    import assistx.owner_auth_backup_witness as witness_module
    from assistx.owner_auth_backup_witness import _read_root_file

    _pretend_root_owned_directory_chain(monkeypatch)
    _pretend_root_owned_files(monkeypatch, witness_module)
    untrusted = tmp_path / "untrusted"
    untrusted.mkdir(mode=0o770)
    untrusted.chmod(0o770)
    target = untrusted / "config.json"
    target.write_text("{}")
    target.chmod(0o600)

    with pytest.raises(OwnerAuthBackupWitnessHold, match="parent directory custody"):
        _read_root_file(target, label="test", maximum_bytes=32)


def test_witness_config_rejects_non_tpm_anchor_before_client_setup(tmp_path, monkeypatch):
    import json

    import assistx.owner_auth_backup_witness as witness_module

    config_path = tmp_path / "witness.json"
    config_path.write_text(json.dumps({
        "schema": witness_module.CONFIG_SCHEMA,
        "base_url": "https://witness.example:9443",
        "ca_file": "/not/read/ca.pem",
        "client_cert": "/not/read/client.crt",
        "client_key": "/not/read/client.key",
        "public_key_file": "/not/read/public.key",
        "scope_id": "owner-auth-backup-deathstar",
        "epoch": 1,
        "tpm_anchor": False,
    }))
    config_path.chmod(0o600)
    _pretend_root_owned_directory_chain(monkeypatch)
    _pretend_root_owned_files(monkeypatch, witness_module)
    with pytest.raises(OwnerAuthBackupWitnessHold, match="TPM-anchored"):
        witness_module.load_owner_auth_backup_witness(
            config_path,
            host="deathstar-XPS-8920",
            generation_schema="assistx.owner-auth-backup-generation.v1",
            backup_filename="deathstar-owner-auth.gpg",
            credential_bytes=32,
        )


def test_backup_generation_writer_anchors_only_after_local_durable_publication(
    tmp_path, monkeypatch,
):
    import hashlib
    import json
    from types import SimpleNamespace

    import backup_graph_checkpoint_tpm_owner_auth as backup

    monkeypatch.setattr(backup.os, "fchown", lambda *args: None)
    original_fstat = backup.os.fstat

    def root_fstat(fd):
        info = original_fstat(fd)
        return SimpleNamespace(
            st_mode=info.st_mode,
            st_uid=0,
            st_gid=0,
            st_nlink=info.st_nlink,
            st_size=info.st_size,
            st_dev=info.st_dev,
            st_ino=info.st_ino,
        )

    monkeypatch.setattr(backup.os, "fstat", root_fstat)
    auth_file = tmp_path / "etc" / "assistx-witness" / "owner.auth"
    auth_file.parent.mkdir(parents=True, mode=0o700)
    auth_file.parent.chmod(0o700)
    monkeypatch.setattr(backup, "DEFAULT_AUTH_FILE", auth_file)
    monkeypatch.setattr(backup, "_check_credential_directory", lambda **_: None)

    media = tmp_path / "usb"
    media.mkdir()
    backup_file = media / backup.BACKUP_FILENAME
    blob = b"synthetic-encrypted-owner-auth-backup"
    backup._write_backup_file(backup_file, blob)

    binding = FakeBinding()
    binding.fail_without_commit = True
    witness = make_witness(binding)
    with pytest.raises(backup.BackupHold, match="durably committed"):
        backup._record_backup_generation(
            backup_file,
            "usb-serial",
            "filesystem-uuid",
            hashlib.sha256(blob).hexdigest(),
            witness=witness,
        )

    records = list(auth_file.parent.glob(
        backup.BACKUP_GENERATION_PREFIX + "*.json"
    ))
    assert len(records) == 1
    record = json.loads(records[0].read_text())
    assert record["generation"] == 1
    assert binding.head is None

    # The local record is not discarded. An explicit retry can anchor that
    # exact record after the remote witness becomes reachable.
    binding.fail_without_commit = False
    assert witness.advance_generation(record) == "anchored"
    assert witness.require_generation(record) == binding.head


def test_backup_generation_writer_refuses_local_rollback_before_append(
    tmp_path, monkeypatch,
):
    import hashlib
    from types import SimpleNamespace

    import backup_graph_checkpoint_tpm_owner_auth as backup

    monkeypatch.setattr(backup.os, "fchown", lambda *args: None)
    original_fstat = backup.os.fstat

    def root_fstat(fd):
        info = original_fstat(fd)
        return SimpleNamespace(
            st_mode=info.st_mode,
            st_uid=0,
            st_gid=0,
            st_nlink=info.st_nlink,
            st_size=info.st_size,
            st_dev=info.st_dev,
            st_ino=info.st_ino,
        )

    monkeypatch.setattr(backup.os, "fstat", root_fstat)
    auth_file = tmp_path / "etc" / "assistx-witness" / "owner.auth"
    auth_file.parent.mkdir(parents=True, mode=0o700)
    auth_file.parent.chmod(0o700)
    monkeypatch.setattr(backup, "DEFAULT_AUTH_FILE", auth_file)
    monkeypatch.setattr(backup, "_check_credential_directory", lambda **_: None)

    media = tmp_path / "usb"
    media.mkdir()
    backup_file = media / backup.BACKUP_FILENAME
    blob = b"synthetic-encrypted-owner-auth-backup"
    backup._write_backup_file(backup_file, blob)

    binding = FakeBinding()
    binding.head = {"sequence": 1, "checksum": "f" * 64}
    witness = make_witness(binding)
    with pytest.raises(backup.BackupHold, match="not aligned"):
        backup._record_backup_generation(
            backup_file,
            "usb-serial",
            "filesystem-uuid",
            hashlib.sha256(blob).hexdigest(),
            witness=witness,
        )
    assert not list(auth_file.parent.glob(
        backup.BACKUP_GENERATION_PREFIX + "*.json"
    ))


def test_cli_requires_witness_unless_local_only_is_explicit(monkeypatch, capsys):
    import backup_graph_checkpoint_tpm_owner_auth as backup

    monkeypatch.setattr(backup, "_check_root", lambda: None)
    monkeypatch.setattr(backup, "_check_host", lambda: None)
    monkeypatch.setattr(
        backup,
        "_prompt_passphrase",
        lambda **_: pytest.fail("must not prompt without a rollback witness"),
    )
    common = [
        "backup",
        "--directory", "/tmp/backup",
        "--expected-device-serial", "serial",
        "--expected-filesystem-uuid", "uuid",
        "--confirm-removable-backup", backup.BACKUP_CONFIRMATION,
    ]
    rc = backup.main(common)
    assert rc == 2
    assert "witness config is required" in capsys.readouterr().out

    local_only_wrong_confirmation = common[:-1] + ["not-the-confirmation"]
    rc = backup.main(local_only_wrong_confirmation + ["--allow-local-only"])
    assert rc == 2
    assert "explicit removable-media backup confirmation" in capsys.readouterr().out


def test_witness_identity_cli_prints_registration_digest(capsys):
    import json

    import backup_graph_checkpoint_tpm_owner_auth as backup

    rc = backup.main(["witness-identity"])
    output = json.loads(capsys.readouterr().out)
    expected = build_identity_sha256(
        host=backup.EXPECTED_HOSTNAME,
        generation_schema=backup.BACKUP_GENERATION_SCHEMA,
        backup_filename=backup.BACKUP_FILENAME,
        credential_bytes=backup.AUTH_BYTES,
        scope_id=backup.DEFAULT_WITNESS_SCOPE,
        epoch=backup.DEFAULT_WITNESS_EPOCH,
    )
    assert rc == 0
    assert output["identity_sha256"] == expected
    assert output["tpm_anchor_required"] is True


def test_unanchored_sqlite_authority_rejects_backup_witness_scope(tmp_path):
    from assistx.heavy_agent_graph_witness import (
        SQLiteWitnessAuthority,
        WitnessBinding,
    )

    authority = SQLiteWitnessAuthority.provision(tmp_path / "ordinary-witness")
    identity = build_identity_sha256(
        host="deathstar-XPS-8920",
        generation_schema="assistx.owner-auth-backup-generation.v1",
        backup_filename="deathstar-owner-auth.gpg",
        credential_bytes=32,
        scope_id="owner-auth-backup-deathstar",
        epoch=1,
    )
    authority.register_scope("owner-auth-backup-deathstar", 1, identity)
    binding = WitnessBinding(
        "owner-auth-backup-deathstar",
        1,
        authority.public_key,
        authority,
        require_tpm_anchor=True,
    )
    witness = OwnerAuthBackupWitness(
        binding=binding,
        identity_sha256=identity,
        scope_id="owner-auth-backup-deathstar",
        epoch=1,
    )
    with pytest.raises(OwnerAuthBackupWitnessHold, match="read failed"):
        witness.read_head()


def test_anchor_refuses_unset_tpm_owner_auth_before_advancing_witness(
    tmp_path, monkeypatch,
):
    import backup_graph_checkpoint_tpm_owner_auth as backup

    monkeypatch.setattr(backup, "_check_root", lambda: None)
    monkeypatch.setattr(backup, "_check_host", lambda: None)
    monkeypatch.setattr(
        backup,
        "validate_removable_directory",
        lambda *args, **kwargs: {"filesystem": "ext4", "device_bus": "usb"},
    )
    monkeypatch.setattr(backup, "_read_backup_file", lambda path, **kwargs: b"encrypted")
    monkeypatch.setattr(backup, "decrypt_credential", lambda blob, phrase: b"X" * 32)
    monkeypatch.setattr(backup, "_read_owner_auth", lambda: b"X" * 32)
    monkeypatch.setattr(backup, "read_physical_preflight", lambda device: {"read_only": True})
    monkeypatch.setattr(
        backup,
        "validate_deathstar_tpm_identity",
        lambda preflight: {"owner_auth_set": False},
    )
    monkeypatch.setattr(
        backup,
        "verify_owner_auth_bytes_works",
        lambda *args: pytest.fail("must not attempt credential proof when ownerAuthSet is unset"),
    )

    binding = FakeBinding()
    witness = make_witness(binding)
    with pytest.raises(backup.BackupHold, match="ownerAuthSet is unset"):
        backup.anchor_owner_auth_backup(
            tmp_path / backup.BACKUP_FILENAME,
            "serial",
            "uuid",
            "passphrase-is-not-used",
            witness=witness,
        )
    assert binding.head is None


def test_anchor_proves_tpm_auth_and_serializes_remote_cas_under_local_lock(
    tmp_path, monkeypatch,
):
    import backup_graph_checkpoint_tpm_owner_auth as backup

    events = []
    secret = b"X" * 32
    blob = b"encrypted-owner-auth-backup"
    record = generation(1, ZERO_DIGEST, "c" * 64)

    monkeypatch.setattr(backup, "_check_root", lambda: None)
    monkeypatch.setattr(backup, "_check_host", lambda: None)
    monkeypatch.setattr(
        backup,
        "validate_removable_directory",
        lambda *args, **kwargs: {"filesystem": "ext4", "device_bus": "usb"},
    )
    monkeypatch.setattr(backup, "_read_backup_file", lambda path, **kwargs: blob)
    monkeypatch.setattr(backup, "decrypt_credential", lambda value, phrase: secret)
    monkeypatch.setattr(backup, "_read_owner_auth", lambda: secret)
    monkeypatch.setattr(backup, "read_physical_preflight", lambda device: {"qualified": True})
    monkeypatch.setattr(
        backup,
        "validate_deathstar_tpm_identity",
        lambda preflight: {"owner_auth_set": True},
    )
    monkeypatch.setattr(
        backup,
        "verify_owner_auth_bytes_works",
        lambda candidate, env: events.append("tpm-auth-proof")
        if candidate == secret
        else pytest.fail("wrong credential passed to TPM proof"),
    )
    monkeypatch.setattr(backup, "_env", lambda device: {})
    monkeypatch.setattr(
        backup,
        "_open_backup_generation_lock",
        lambda: (events.append("lock") or 10, 11),
    )
    monkeypatch.setattr(
        backup,
        "_close_backup_generation_lock",
        lambda directory_fd, lock_fd: events.append("unlock"),
    )
    monkeypatch.setattr(
        backup,
        "_require_current_backup_generation_at",
        lambda directory_fd, value, serial, uuid: record,
    )

    class OrderedBinding(FakeBinding):
        def advance(self, identity_sha256, expected, proposed):
            events.append("witness-cas")
            return super().advance(identity_sha256, expected, proposed)

    binding = OrderedBinding()
    witness = make_witness(binding)
    report = backup.anchor_owner_auth_backup(
        tmp_path / backup.BACKUP_FILENAME,
        "serial",
        "uuid",
        "test-passphrase",
        witness=witness,
    )
    assert report["status"] == "PASS"
    assert report["witness_anchor_status"] == "anchored"
    assert report["rollback_protection"] == "TPM_ANCHORED_WITNESS"
    assert events == ["tpm-auth-proof", "lock", "witness-cas", "unlock"]


def test_anchor_refuses_media_identity_change_during_tpm_proof(
    tmp_path, monkeypatch,
):
    import backup_graph_checkpoint_tpm_owner_auth as backup

    secret = b"X" * 32
    blob = b"encrypted-owner-auth-backup"
    record = generation(1, ZERO_DIGEST, "c" * 64)
    first_media = {"filesystem": "ext4", "device_bus": "usb", "device_serial": "serial-1"}
    changed_media = {"filesystem": "ext4", "device_bus": "usb", "device_serial": "serial-2"}
    media_state = {"value": first_media}

    monkeypatch.setattr(backup, "_check_root", lambda: None)
    monkeypatch.setattr(backup, "_check_host", lambda: None)
    monkeypatch.setattr(
        backup, "validate_removable_directory",
        lambda *args, **kwargs: media_state["value"],
    )
    monkeypatch.setattr(backup, "_read_backup_file", lambda path, **kwargs: blob)
    monkeypatch.setattr(backup, "decrypt_credential", lambda value, phrase: secret)
    monkeypatch.setattr(backup, "_read_owner_auth", lambda: secret)
    monkeypatch.setattr(backup, "read_physical_preflight", lambda device: {"qualified": True})
    monkeypatch.setattr(
        backup, "validate_deathstar_tpm_identity",
        lambda preflight: {"owner_auth_set": True},
    )

    def change_media(candidate, env):
        assert candidate == secret
        media_state["value"] = changed_media

    monkeypatch.setattr(backup, "verify_owner_auth_bytes_works", change_media)
    monkeypatch.setattr(backup, "_env", lambda device: {})
    monkeypatch.setattr(backup, "_open_backup_generation_lock", lambda: (10, 11))
    monkeypatch.setattr(backup, "_close_backup_generation_lock", lambda *args: None)
    monkeypatch.setattr(
        backup, "_require_current_backup_generation_at",
        lambda *args: record,
    )

    binding = FakeBinding()
    witness = make_witness(binding)
    with pytest.raises(backup.BackupHold, match="media identity changed"):
        backup.anchor_owner_auth_backup(
            tmp_path / backup.BACKUP_FILENAME,
            "serial", "uuid", "test-passphrase", witness=witness,
        )
    assert binding.head is None


def test_anchor_refuses_removable_backup_change_during_tpm_proof(
    tmp_path, monkeypatch,
):
    import backup_graph_checkpoint_tpm_owner_auth as backup

    secret = b"X" * 32
    original_blob = b"original-encrypted-owner-auth-backup"
    changed_blob = b"changed-encrypted-owner-auth-backup"
    reads = iter((original_blob, changed_blob))

    monkeypatch.setattr(backup, "_check_root", lambda: None)
    monkeypatch.setattr(backup, "_check_host", lambda: None)
    monkeypatch.setattr(
        backup,
        "validate_removable_directory",
        lambda *args, **kwargs: {"filesystem": "ext4", "device_bus": "usb"},
    )
    monkeypatch.setattr(
        backup, "_read_backup_file", lambda path, **kwargs: next(reads)
    )
    monkeypatch.setattr(
        backup, "decrypt_credential", lambda blob, phrase: secret
    )
    monkeypatch.setattr(backup, "_read_owner_auth", lambda: secret)
    monkeypatch.setattr(
        backup, "read_physical_preflight", lambda device: {"qualified": True}
    )
    monkeypatch.setattr(
        backup,
        "validate_deathstar_tpm_identity",
        lambda preflight: {"owner_auth_set": True},
    )
    monkeypatch.setattr(
        backup, "verify_owner_auth_bytes_works", lambda candidate, env: None
    )
    monkeypatch.setattr(backup, "_env", lambda device: {})
    events = []
    record = generation(1, ZERO_DIGEST, "c" * 64)
    monkeypatch.setattr(
        backup,
        "_open_backup_generation_lock",
        lambda: (events.append("lock") or 10, 11),
    )
    monkeypatch.setattr(
        backup,
        "_close_backup_generation_lock",
        lambda directory_fd, lock_fd: events.append("unlock"),
    )
    monkeypatch.setattr(
        backup,
        "_require_current_backup_generation_at",
        lambda directory_fd, value, serial, uuid: events.append("local-head") or record,
    )

    binding = FakeBinding()
    witness = make_witness(binding)
    with pytest.raises(backup.BackupHold, match="changed during TPM proof"):
        backup.anchor_owner_auth_backup(
            tmp_path / backup.BACKUP_FILENAME,
            "serial",
            "uuid",
            "test-passphrase",
            witness=witness,
        )
    assert events == ["lock", "local-head", "unlock"]
    assert binding.head is None