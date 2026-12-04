"""Owner hierarchy authorization changes require an explicit safe ceremony."""
import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import set_graph_checkpoint_tpm_owner_auth as ceremony


def report(*, owner=False, lockout=True, in_lockout=False, manufacturer="INTC",
           firmware_1="0xB0008", firmware_2="0x320D62", range_clear=True):
    return {
        "status": "PASS" if range_clear else "HOLD",
        "tpm": {
            "family": "2.0",
            "manufacturer": manufacturer,
            "firmware_version_1": firmware_1,
            "firmware_version_2": firmware_2,
            "sha256_supported": True,
            "required_commands_supported": True,
            "nv_extend_digest_size_supported": True,
            "application_range_clear": range_clear,
            "hierarchy_auth": {
                "owner_auth_set": owner,
                "endorsement_auth_set": False,
                "lockout_auth_set": lockout,
                "in_lockout": in_lockout,
            },
        },
    }


def test_root_and_hostname_gates_are_exact(monkeypatch):
    monkeypatch.setattr(ceremony.os, "geteuid", lambda: 1000)
    with pytest.raises(ceremony.CeremonyHold, match="run this operator ceremony as root"):
        ceremony._check_root()
    monkeypatch.setattr(ceremony.os, "geteuid", lambda: 0)
    monkeypatch.setattr(ceremony.platform, "node", lambda: "x1-370")
    with pytest.raises(ceremony.CeremonyHold, match="host identity mismatch"):
        ceremony._check_host()


def test_credential_directory_creation_and_mode_are_fail_closed(tmp_path, monkeypatch):
    auth_file = tmp_path / "assistx-witness" / "owner.auth"
    monkeypatch.setattr(ceremony, "DEFAULT_AUTH_FILE", auth_file)
    original_stat = Path.stat
    original_lstat = Path.lstat

    def fake_stat(path, *args, **kwargs):
        if path == Path("/etc"):
            return SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_uid=0)
        return original_stat(path, *args, **kwargs)

    def fake_lstat(path, *args, **kwargs):
        if path == auth_file.parent:
            actual = original_lstat(path, *args, **kwargs)
            return SimpleNamespace(
                st_mode=actual.st_mode, st_uid=0, st_gid=0
            )
        return original_lstat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", fake_stat)
    monkeypatch.setattr(Path, "lstat", fake_lstat)
    ceremony._check_credential_directory(create=True)
    assert auth_file.parent.stat().st_uid == os.geteuid()
    assert stat.S_IMODE(auth_file.parent.stat().st_mode) == 0o700
    auth_file.parent.chmod(0o750)
    with pytest.raises(ceremony.CeremonyHold, match="mode 0700"):
        ceremony._check_credential_directory(create=False)


def test_validate_owner_auth_stat_requires_root_private_single_link_32_bytes():
    good = SimpleNamespace(
        st_mode=stat.S_IFREG | 0o600,
        st_uid=0,
        st_gid=0,
        st_nlink=1,
        st_size=32,
    )
    ceremony.validate_owner_auth_stat(good)
    for bad in (
        SimpleNamespace(**{**vars(good), "st_mode": stat.S_IFREG | 0o640}),
        SimpleNamespace(**{**vars(good), "st_uid": 1000}),
        SimpleNamespace(**{**vars(good), "st_gid": 1000}),
        SimpleNamespace(**{**vars(good), "st_nlink": 2}),
        SimpleNamespace(**{**vars(good), "st_size": 31}),
        SimpleNamespace(**{**vars(good), "st_mode": stat.S_IFLNK | 0o600}),
    ):
        with pytest.raises(ceremony.CeremonyHold):
            ceremony.validate_owner_auth_stat(bad)


def prepare_atomic_generator_target(tmp_path, monkeypatch):
    auth_file = tmp_path / "assistx-witness" / "owner.auth"
    monkeypatch.setattr(ceremony, "DEFAULT_AUTH_FILE", auth_file)
    monkeypatch.setattr(ceremony, "_check_root", lambda: None)
    monkeypatch.setattr(ceremony, "_check_host", lambda: None)

    def prepare_directory(*, create):
        assert create is True
        auth_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        auth_file.parent.chmod(0o700)

    monkeypatch.setattr(ceremony, "_check_credential_directory", prepare_directory)
    monkeypatch.setattr(ceremony.os, "fchown", lambda fd, uid, gid: None)
    original_fstat = ceremony.os.fstat

    def root_owned_fstat(fd):
        info = original_fstat(fd)
        return SimpleNamespace(
            st_mode=info.st_mode, st_uid=0, st_gid=0,
            st_nlink=info.st_nlink, st_size=info.st_size,
            st_dev=info.st_dev, st_ino=info.st_ino,
        )

    monkeypatch.setattr(ceremony.os, "fstat", root_owned_fstat)
    return auth_file


def test_generate_owner_auth_publishes_only_after_fsync_and_readback(
    tmp_path, monkeypatch,
):
    auth_file = prepare_atomic_generator_target(tmp_path, monkeypatch)
    original_fsync = ceremony.os.fsync
    original_link = ceremony.os.link
    fsynced_inodes = set()
    observed = []

    def track_fsync(fd):
        info = ceremony.os.fstat(fd)
        if stat.S_ISREG(info.st_mode) and info.st_size == ceremony.AUTH_BYTES:
            fsynced_inodes.add((info.st_dev, info.st_ino))
        return original_fsync(fd)

    def inspect_link(source, destination, **kwargs):
        assert not auth_file.exists(), "final credential path became visible before publication"
        source_fd = ceremony.os.open(
            source, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW,
            dir_fd=kwargs["src_dir_fd"],
        )
        try:
            info = ceremony.os.fstat(source_fd)
            assert info.st_size == ceremony.AUTH_BYTES
            staged = ceremony.os.read(source_fd, ceremony.AUTH_BYTES + 1)
            assert len(staged) == ceremony.AUTH_BYTES
            assert (info.st_dev, info.st_ino) in fsynced_inodes
        finally:
            ceremony.os.close(source_fd)
        observed.append(destination)
        return original_link(source, destination, **kwargs)

    monkeypatch.setattr(ceremony.os, "fsync", track_fsync)
    monkeypatch.setattr(ceremony.os, "link", inspect_link)
    report = ceremony.generate_owner_auth_file()
    assert observed == [auth_file.name]
    assert len(auth_file.read_bytes()) == ceremony.AUTH_BYTES
    assert auth_file.stat().st_nlink == 1
    assert report["credential_publication"].startswith("fsynced same-directory temporary")
    assert report["credential_lock"] == "exclusive flock"
    assert not list(auth_file.parent.glob(ceremony.OWNER_AUTH_TEMP_PREFIX + "[0-9a-f]" * 32))


def test_generate_owner_auth_handles_short_writes_without_exposing_partial_file(
    tmp_path, monkeypatch,
):
    auth_file = prepare_atomic_generator_target(tmp_path, monkeypatch)
    original_write = ceremony.os.write
    calls = []

    def short_write(fd, value):
        assert not auth_file.exists()
        calls.append(len(value))
        return original_write(fd, value[:5])

    monkeypatch.setattr(ceremony.os, "write", short_write)
    ceremony.generate_owner_auth_file()
    assert len(calls) > 1
    assert len(auth_file.read_bytes()) == ceremony.AUTH_BYTES


def test_generate_owner_auth_write_failure_leaves_no_final_path_or_temp(
    tmp_path, monkeypatch,
):
    auth_file = prepare_atomic_generator_target(tmp_path, monkeypatch)
    monkeypatch.setattr(
        ceremony.os, "write",
        lambda *_: (_ for _ in ()).throw(OSError("synthetic ENOSPC")),
    )
    with pytest.raises(ceremony.CeremonyHold, match="cannot durably publish"):
        ceremony.generate_owner_auth_file()
    assert not auth_file.exists()
    assert not list(auth_file.parent.glob(ceremony.OWNER_AUTH_TEMP_PREFIX + "[0-9a-f]" * 32))


def test_generate_owner_auth_fsync_failure_before_link_leaves_no_final_path(
    tmp_path, monkeypatch,
):
    auth_file = prepare_atomic_generator_target(tmp_path, monkeypatch)
    original_fsync = ceremony.os.fsync

    def fail_credential_fsync(fd):
        info = ceremony.os.fstat(fd)
        if stat.S_ISREG(info.st_mode) and info.st_size == ceremony.AUTH_BYTES:
            raise OSError("synthetic file fsync failure")
        return original_fsync(fd)

    monkeypatch.setattr(ceremony.os, "fsync", fail_credential_fsync)
    with pytest.raises(ceremony.CeremonyHold, match="cannot durably publish"):
        ceremony.generate_owner_auth_file()
    assert not auth_file.exists()
    assert not list(auth_file.parent.glob(ceremony.OWNER_AUTH_TEMP_PREFIX + "[0-9a-f]" * 32))


def test_generate_owner_auth_cleans_prepublication_orphan_after_restart(
    tmp_path, monkeypatch,
):
    auth_file = prepare_atomic_generator_target(tmp_path, monkeypatch)
    auth_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    stale = auth_file.parent / (ceremony.OWNER_AUTH_TEMP_PREFIX + "e" * 32)
    stale.write_bytes(b"partial")
    stale.chmod(0o600)
    ceremony.generate_owner_auth_file()
    assert len(auth_file.read_bytes()) == ceremony.AUTH_BYTES
    assert not stale.exists()


def test_generate_owner_auth_cleans_legacy_restore_temp_after_upgrade(
    tmp_path, monkeypatch,
):
    auth_file = prepare_atomic_generator_target(tmp_path, monkeypatch)
    auth_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    legacy_prefix = ceremony.OWNER_AUTH_LEGACY_TEMP_PREFIXES[0]
    stale = auth_file.parent / (legacy_prefix + "f" * 32)
    stale.write_bytes(b"partial")
    stale.chmod(0o600)
    ceremony.generate_owner_auth_file()
    assert len(auth_file.read_bytes()) == ceremony.AUTH_BYTES
    assert not stale.exists()


def test_generate_owner_auth_never_overwrites_even_matching_existing_bytes(
    tmp_path, monkeypatch,
):
    auth_file = prepare_atomic_generator_target(tmp_path, monkeypatch)
    auth_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    existing = b"Z" * ceremony.AUTH_BYTES
    auth_file.write_bytes(existing)
    auth_file.chmod(0o600)
    monkeypatch.setattr(ceremony.secrets, "token_bytes", lambda size: existing)
    with pytest.raises(ceremony.CeremonyHold, match="already exists; refusing overwrite"):
        ceremony.generate_owner_auth_file()
    assert auth_file.read_bytes() == existing


def test_generate_owner_auth_serializes_concurrent_publishers(tmp_path, monkeypatch):
    import fcntl

    auth_file = prepare_atomic_generator_target(tmp_path, monkeypatch)
    auth_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = auth_file.parent / ceremony.OWNER_AUTH_LOCK_FILENAME
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(ceremony.CeremonyHold, match="already in progress"):
            ceremony.generate_owner_auth_file()
        assert not auth_file.exists()
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_generate_owner_auth_creates_random_32_byte_file_without_overwrite(
    tmp_path, monkeypatch,
):
    auth_file = tmp_path / "assistx-witness" / "owner.auth"
    monkeypatch.setattr(ceremony, "DEFAULT_AUTH_FILE", auth_file)
    monkeypatch.setattr(ceremony, "_check_root", lambda: None)
    monkeypatch.setattr(ceremony, "_check_host", lambda: None)

    def prepare_directory(*, create):
        assert create is True
        auth_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        auth_file.parent.chmod(0o700)

    monkeypatch.setattr(ceremony, "_check_credential_directory", prepare_directory)
    monkeypatch.setattr(ceremony.os, "fchown", lambda fd, uid, gid: None)
    original_fstat = ceremony.os.fstat

    def root_owned_fstat(fd):
        info = original_fstat(fd)
        return SimpleNamespace(
            st_mode=info.st_mode, st_uid=0, st_gid=0,
            st_nlink=info.st_nlink, st_size=info.st_size,
            st_dev=info.st_dev, st_ino=info.st_ino,
        )

    monkeypatch.setattr(ceremony.os, "fstat", root_owned_fstat)

    first = ceremony.generate_owner_auth_file()
    secret = auth_file.read_bytes()
    assert len(secret) == 32
    assert auth_file.stat().st_mode & 0o777 == 0o600
    assert first["credential_bytes"] == 32
    assert first["secret_contents_recorded"] is False
    assert secret.hex() not in str(first)

    with pytest.raises(ceremony.CeremonyHold, match="refusing overwrite"):
        ceremony.generate_owner_auth_file()
    assert auth_file.read_bytes() == secret


def test_validate_owner_auth_file_rejects_symlink(tmp_path, monkeypatch):
    target = tmp_path / "secret"
    target.write_bytes(bytes(32))
    link = tmp_path / "owner.auth"
    link.symlink_to(target)
    monkeypatch.setattr(ceremony, "DEFAULT_AUTH_FILE", link)
    monkeypatch.setattr(ceremony, "_check_credential_directory", lambda **_: None)
    with pytest.raises(ceremony.CeremonyHold, match="regular file|cannot be opened safely"):
        ceremony.validate_owner_auth_file(link)


def test_validate_owner_auth_file_rejects_fifo_without_blocking(tmp_path, monkeypatch):
    auth_file = tmp_path / "owner.auth"
    os.mkfifo(auth_file, 0o600)
    monkeypatch.setattr(ceremony, "DEFAULT_AUTH_FILE", auth_file)
    monkeypatch.setattr(ceremony, "_check_credential_directory", lambda **_: None)
    with pytest.raises(ceremony.CeremonyHold, match="regular file"):
        ceremony.validate_owner_auth_file(auth_file)


def test_validate_owner_auth_file_checks_root_owned_file_metadata(tmp_path, monkeypatch):
    auth_file = tmp_path / "owner.auth"
    auth_file.write_bytes(bytes(32))
    monkeypatch.setattr(ceremony, "DEFAULT_AUTH_FILE", auth_file)
    monkeypatch.setattr(ceremony, "_check_credential_directory", lambda **_: None)
    actual = os.stat(auth_file)
    monkeypatch.setattr(
        ceremony.os, "fstat",
        lambda _: SimpleNamespace(
            st_mode=stat.S_IFREG | 0o600, st_uid=0, st_gid=0,
            st_nlink=1, st_size=32, st_dev=actual.st_dev, st_ino=actual.st_ino,
        ),
    )
    assert ceremony.validate_owner_auth_file(auth_file) == auth_file


@pytest.mark.parametrize(
    "raw,expected",
    [
        (b"", []),
        (b"- 0x80000000\n", ["0x80000000"]),
        (b"- 0x80000000\n- 0x80000001\n", ["0x80000000", "0x80000001"]),
    ],
)
def test_parse_transient_handles(raw, expected):
    assert ceremony.parse_transient_handles(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        b"not a handle\n",
        b"- 0x00000001\n",
        b"- 0x800000000\n",
        b"- 0x80000000\n- 0x80000000\n",
        b"\xff",
    ],
)
def test_parse_transient_handles_rejects_malformed_or_non_transient_output(raw):
    with pytest.raises(ceremony.CeremonyHold):
        ceremony.parse_transient_handles(raw)


def test_set_owner_auth_refuses_direct_tpm_device_before_any_operation(monkeypatch):
    monkeypatch.setattr(
        ceremony, "validate_owner_auth_file",
        lambda _: pytest.fail("direct TPM device must be rejected before file access"),
    )
    with pytest.raises(ceremony.CeremonyHold, match="requires /dev/tpmrm0"):
        ceremony.set_owner_auth("/dev/tpm0", Path("/unused"))


def test_tpm_identity_validation_allows_recovery_after_nv_range_is_occupied():
    state = report(owner=True, range_clear=False)
    hierarchy = ceremony.validate_deathstar_tpm_identity(state)
    assert hierarchy["owner_auth_set"] is True


def test_set_owner_auth_refuses_if_owner_auth_is_already_set(tmp_path, monkeypatch):
    auth_file = tmp_path / "owner.auth"
    monkeypatch.setattr(ceremony, "validate_owner_auth_file", lambda path: path)
    monkeypatch.setattr(ceremony, "read_physical_preflight", lambda _: report(owner=True))
    writes = []
    monkeypatch.setattr(ceremony, "_run", lambda *args, **kwargs: writes.append(args))
    with pytest.raises(ceremony.CeremonyHold, match="ownerAuthSet must be unset"):
        ceremony.set_owner_auth("/dev/tpmrm0", auth_file)
    assert writes == []


@pytest.mark.parametrize("state,reason", [
    (report(lockout=False), "lockoutAuthSet is false"),
    (report(in_lockout=True), "dictionary-attack lockout"),
    (report(manufacturer="SWTP"), "physical TPM identity"),
    (report(firmware_1="0x1234"), "physical TPM identity"),
    (report(range_clear=False), "reserved NV application range"),
])
def test_set_owner_auth_fails_closed_on_unsafe_hardware_state(
    tmp_path, monkeypatch, state, reason,
):
    monkeypatch.setattr(ceremony, "validate_owner_auth_file", lambda path: path)
    monkeypatch.setattr(ceremony, "read_physical_preflight", lambda _: state)
    writes = []
    monkeypatch.setattr(ceremony, "_run", lambda *args, **kwargs: writes.append(args))
    with pytest.raises(ceremony.CeremonyHold, match=reason):
        ceremony.set_owner_auth("/dev/tpmrm0", tmp_path / "owner.auth")
    assert writes == []


def test_set_owner_auth_preserves_credential_if_change_command_is_ambiguous(
    tmp_path, monkeypatch,
):
    auth_file = tmp_path / "owner.auth"
    monkeypatch.setattr(ceremony, "validate_owner_auth_file", lambda path: path)
    monkeypatch.setattr(ceremony, "read_physical_preflight", lambda _: report(owner=False))

    def ambiguous_change(tool, *args, **kwargs):
        assert tool == "tpm2_changeauth"
        raise ceremony.CeremonyHold("synthetic transport loss after TPM dispatch")

    monkeypatch.setattr(ceremony, "_run", ambiguous_change)
    with pytest.raises(ceremony.CeremonyHold, match="may have succeeded.*preserve the credential"):
        ceremony.set_owner_auth("/dev/tpmrm0", auth_file)


def test_set_owner_auth_holds_if_post_change_hardware_verification_fails(
    tmp_path, monkeypatch,
):
    auth_file = tmp_path / "owner.auth"
    reports = iter([report(owner=False), report(owner=True, firmware_2="0xBAD")])
    monkeypatch.setattr(ceremony, "validate_owner_auth_file", lambda path: path)
    monkeypatch.setattr(ceremony, "read_physical_preflight", lambda _: next(reports))
    writes = []
    monkeypatch.setattr(ceremony, "_run", lambda tool, *args, **kwargs: writes.append(tool))
    with pytest.raises(ceremony.CeremonyHold, match="change may have succeeded"):
        ceremony.set_owner_auth("/dev/tpmrm0", auth_file)
    assert writes == ["tpm2_changeauth"]


def test_set_owner_auth_holds_if_credential_proof_fails(tmp_path, monkeypatch):
    auth_file = tmp_path / "owner.auth"
    reports = iter([report(owner=False), report(owner=True)])
    monkeypatch.setattr(ceremony, "validate_owner_auth_file", lambda path: path)
    monkeypatch.setattr(ceremony, "read_physical_preflight", lambda _: next(reports))
    monkeypatch.setattr(
        ceremony, "verify_owner_auth_works",
        lambda *args: (_ for _ in ()).throw(
            ceremony.CeremonyHold("synthetic credential proof failure")
        ),
    )
    monkeypatch.setattr(ceremony, "_run", lambda *args, **kwargs: b"")
    with pytest.raises(ceremony.CeremonyHold, match="ownerAuthSet=1 but credential authentication"):
        ceremony.set_owner_auth("/dev/tpmrm0", auth_file)


def test_set_owner_auth_uses_file_auth_and_verifies_with_transient_primary(
    tmp_path, monkeypatch,
):
    auth_file = tmp_path / "owner.auth"
    reports = iter([report(owner=False), report(owner=True)])
    monkeypatch.setattr(ceremony, "validate_owner_auth_file", lambda path: path)
    monkeypatch.setattr(ceremony, "read_physical_preflight", lambda _: next(reports))

    class TempDirectory:
        def __init__(self, **kwargs):
            self.path = tmp_path / "verify"
            self.path.mkdir(exist_ok=True)

        def __enter__(self):
            return str(self.path)

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(ceremony.tempfile, "TemporaryDirectory", TempDirectory)
    calls = []

    def fake_run(tool, args, env, *, timeout=20):
        calls.append((tool, list(args), dict(env)))
        if tool == "tpm2_createprimary":
            context = Path(args[args.index("-c") + 1])
            context.write_text("synthetic transient context")
        elif tool == "tpm2_getcap":
            assert args == ["handles-transient"]
            return b""
        return b""

    monkeypatch.setattr(ceremony, "_run", fake_run)
    result = ceremony.set_owner_auth("/dev/tpmrm0", auth_file)

    assert [call[0] for call in calls] == [
        "tpm2_changeauth", "tpm2_getcap", "tpm2_createprimary", "tpm2_getcap"
    ]
    change_args = calls[0][1]
    assert change_args == [
        "-c", "owner", "-p", "file:/dev/null", "file:" + str(auth_file)
    ]
    assert "tpm2_createprimary" == calls[2][0]
    assert calls[2][1][calls[2][1].index("-P") + 1] == "file:" + str(auth_file)
    assert result["status"] == "PASS"
    assert result["owner_auth_set"] is True
    assert result["owner_credential_verified"] is True
    assert result["transient_primary_released_by_resource_manager"] is True
    assert result["lockout_auth_modified"] is False
    assert result["nv_index_modified"] is False
    assert result["secret_contents_recorded"] is False


def test_verify_owner_auth_bytes_uses_anonymous_memfd_and_releases_transient(
    tmp_path, monkeypatch,
):
    secret = b"M" * ceremony.AUTH_BYTES

    class TempDirectory:
        def __init__(self, **kwargs):
            self.path = tmp_path / "memfd-proof"
            self.path.mkdir(exist_ok=True)

        def __enter__(self):
            return str(self.path)

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(ceremony.tempfile, "TemporaryDirectory", TempDirectory)
    calls = []

    def fake_run(tool, args, env, *, timeout=20, pass_fds=()):
        calls.append((tool, list(args), tuple(pass_fds)))
        if tool == "tpm2_createprimary":
            assert len(pass_fds) == 1
            fd = pass_fds[0]
            assert args[args.index("-P") + 1] == f"file:/proc/self/fd/{fd}"
            with open(f"/proc/self/fd/{fd}", "rb") as credential:
                assert credential.read() == secret
            Path(args[args.index("-c") + 1]).write_text("synthetic context")
        elif tool == "tpm2_getcap":
            assert args == ["handles-transient"]
            return b""
        return b""

    monkeypatch.setattr(ceremony, "_run", fake_run)
    ceremony.verify_owner_auth_bytes_works(secret, {"TPM2TOOLS_TCTI": "device:/dev/tpmrm0"})
    assert [call[0] for call in calls] == [
        "tpm2_getcap", "tpm2_createprimary", "tpm2_getcap"
    ]
    fd = calls[1][2][0]
    with pytest.raises(OSError):
        os.fstat(fd)


def test_tpm_tool_runner_inherits_anonymous_auth_fd(monkeypatch):
    fd = os.memfd_create("assistx-test-auth", getattr(os, "MFD_CLOEXEC", 0))
    try:
        os.write(fd, b"synthetic-auth-fixture")
        os.lseek(fd, 0, os.SEEK_SET)
        monkeypatch.setattr(ceremony, "resolve_tpm_tool", lambda *args, **kwargs: sys.executable)
        script = (
            "import sys; "
            "value = open('/proc/self/fd/' + sys.argv[1], 'rb').read(); "
            "sys.stdout.buffer.write(value)"
        )
        output = ceremony._run(
            "tpm2_createprimary", ["-c", script, str(fd)],
            {"PATH": os.defpath, "LANG": "C", "LC_ALL": "C"},
            pass_fds=(fd,),
        )
        assert output == b"synthetic-auth-fixture"
    finally:
        os.close(fd)


def test_verify_owner_auth_bytes_closes_memfd_if_staging_fails(monkeypatch):
    created = []
    original_create = os.memfd_create

    def tracked_create(*args, **kwargs):
        fd = original_create(*args, **kwargs)
        created.append(fd)
        return fd

    monkeypatch.setattr(ceremony.os, "memfd_create", tracked_create)
    monkeypatch.setattr(
        ceremony.os, "fchmod",
        lambda *_: (_ for _ in ()).throw(OSError("synthetic fchmod failure")),
    )
    with pytest.raises(ceremony.CeremonyHold, match="cannot stage owner authorization"):
        ceremony.verify_owner_auth_bytes_works(b"M" * ceremony.AUTH_BYTES, {})
    assert len(created) == 1
    with pytest.raises(OSError):
        os.fstat(created[0])


def test_verify_owner_auth_refuses_preexisting_transient_objects(tmp_path, monkeypatch):
    auth_file = tmp_path / "owner.auth"
    calls = []

    def fake_run(tool, args, env, *, timeout=20):
        calls.append((tool, list(args)))
        return b"- 0x80000000\n"

    monkeypatch.setattr(ceremony, "_run", fake_run)
    with pytest.raises(ceremony.CeremonyHold, match="already has visible transient"):
        ceremony.verify_owner_auth_works(auth_file, {})
    assert calls == [("tpm2_getcap", ["handles-transient"])]


def test_verify_owner_auth_holds_without_flushing_unexpected_transient(
    tmp_path, monkeypatch,
):
    auth_file = tmp_path / "owner.auth"
    reports = iter([b"", b"- 0x80000000\n"])

    class TempDirectory:
        def __init__(self, **kwargs):
            self.path = tmp_path / "verify-leftover"
            self.path.mkdir(exist_ok=True)

        def __enter__(self):
            return str(self.path)

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(ceremony.tempfile, "TemporaryDirectory", TempDirectory)
    calls = []

    def fake_run(tool, args, env, *, timeout=20):
        calls.append((tool, list(args)))
        if tool == "tpm2_createprimary":
            Path(args[args.index("-c") + 1]).write_text("context")
            return b""
        if tool == "tpm2_getcap":
            return next(reports)
        raise AssertionError(f"unexpected TPM command: {tool}")

    monkeypatch.setattr(ceremony, "_run", fake_run)
    with pytest.raises(ceremony.CeremonyHold, match="did not release the transient primary"):
        ceremony.verify_owner_auth_works(auth_file, {})
    assert [tool for tool, _ in calls] == [
        "tpm2_getcap", "tpm2_createprimary", "tpm2_getcap"
    ]
    assert not any(tool == "tpm2_flushcontext" for tool, _ in calls)


def test_main_requires_explicit_change_and_backup_confirmations(monkeypatch, capsys):
    monkeypatch.setattr(ceremony, "_check_root", lambda: None)
    monkeypatch.setattr(ceremony, "_check_host", lambda: None)
    monkeypatch.setattr(
        ceremony, "set_owner_auth",
        lambda *args: pytest.fail("TPM operation must not run without exact confirmations"),
    )
    rc = ceremony.main([
        "set",
        "--confirm-owner-auth-change", "wrong",
        "--confirm-offline-backup", ceremony.BACKUP_CONFIRMATION,
    ])
    assert rc == 2
    assert '"status": "HOLD"' in capsys.readouterr().out


def test_main_requires_offline_backup_confirmation(monkeypatch, capsys):
    monkeypatch.setattr(ceremony, "_check_root", lambda: None)
    monkeypatch.setattr(ceremony, "_check_host", lambda: None)
    monkeypatch.setattr(
        ceremony, "set_owner_auth",
        lambda *args: pytest.fail("TPM operation must not run without backup confirmation"),
    )
    rc = ceremony.main([
        "set",
        "--confirm-owner-auth-change", ceremony.SET_CONFIRMATION,
        "--confirm-offline-backup", "not-backed-up",
    ])
    assert rc == 2
    assert '"status": "HOLD"' in capsys.readouterr().out


def test_main_refuses_credential_generation_without_exact_confirmation(
    monkeypatch, capsys,
):
    monkeypatch.setattr(ceremony, "_check_root", lambda: None)
    monkeypatch.setattr(ceremony, "_check_host", lambda: None)
    monkeypatch.setattr(
        ceremony, "generate_owner_auth_file",
        lambda: pytest.fail("credential must not be generated without exact confirmation"),
    )
    rc = ceremony.main(["generate", "--confirm-create-owner-auth", "wrong"])
    assert rc == 2
    assert '"status": "HOLD"' in capsys.readouterr().out
