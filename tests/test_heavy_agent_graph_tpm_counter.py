"""TPM NV counter adapter tests; swtpm tests are explicitly simulator-only."""
import os
import shutil
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from assistx.heavy_agent_graph_witness import (
    SQLiteWitnessAuthority,
    TPM2ToolsNvCounter,
    TPMAnchoredSQLiteWitnessAuthority,
    WitnessBinding,
    WitnessCounterError,
)


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _run(tool, args, env):
    result = subprocess.run(
        [tool, *args], env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10, check=False,
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")


def test_counter_rejects_unsafe_configuration(tmp_path):
    with pytest.raises(ValueError, match="index"):
        TPM2ToolsNvCounter(0x2000000, lock_path=tmp_path / "counter.lock")
    with pytest.raises(ValueError, match="absolute"):
        TPM2ToolsNvCounter(0x1500016, lock_path=Path("relative.lock"))
    secret = tmp_path / "owner.auth"
    secret.write_text("owner-secret")
    secret.chmod(0o644)
    with pytest.raises(ValueError, match="private"):
        TPM2ToolsNvCounter(
            0x1500016, lock_path=tmp_path / "counter.lock",
            owner_auth_file=secret,
        )



def test_counter_auth_file_rejects_group_writable_parent(tmp_path):
    auth_dir = tmp_path / "index-auth"
    auth_dir.mkdir(mode=0o770)
    auth_dir.chmod(0o770)
    auth = auth_dir / "counter.auth"
    auth.write_bytes(b"private-index-auth")
    auth.chmod(0o600)

    with pytest.raises(ValueError, match="parent custody"):
        TPM2ToolsNvCounter._private_auth_file(auth)


def test_counter_auth_file_rejects_parent_owned_by_untrusted_account(
    tmp_path, monkeypatch,
):
    auth_dir = tmp_path / "index-auth"
    auth_dir.mkdir(mode=0o700)
    auth = auth_dir / "counter.auth"
    auth.write_bytes(b"private-index-auth")
    auth.chmod(0o600)
    original_lstat = Path.lstat

    def fake_lstat(path):
        info = original_lstat(path)
        if path == auth_dir:
            return SimpleNamespace(
                st_mode=info.st_mode,
                st_uid=os.geteuid() + 1,
                st_gid=info.st_gid,
                st_nlink=info.st_nlink,
                st_size=info.st_size,
            )
        return info

    monkeypatch.setattr(Path, "lstat", fake_lstat)
    with pytest.raises(ValueError, match="parent custody"):
        TPM2ToolsNvCounter._private_auth_file(auth)


def test_counter_auth_file_accepts_sticky_ancestor_owned_by_untrusted_user(
    tmp_path, monkeypatch,
):
    auth_dir = tmp_path / "index-auth"
    auth_dir.mkdir(mode=0o700)
    auth = auth_dir / "counter.auth"
    auth.write_bytes(b"private-index-auth")
    auth.chmod(0o600)
    original_lstat = Path.lstat

    def fake_lstat(path):
        info = original_lstat(path)
        if path == tmp_path:
            return SimpleNamespace(
                st_mode=stat.S_IFDIR | 0o1777,
                st_uid=os.geteuid() + 1,
                st_gid=os.getegid() + 1,
                st_nlink=info.st_nlink,
                st_size=info.st_size,
            )
        return info

    monkeypatch.setattr(Path, "lstat", fake_lstat)
    assert TPM2ToolsNvCounter._private_auth_file(auth) == auth



def test_counter_lock_rejects_group_writable_ancestor(tmp_path):
    untrusted = tmp_path / "untrusted"
    private = untrusted / "private"
    private.mkdir(parents=True, mode=0o700)
    untrusted.chmod(0o770)
    with pytest.raises(ValueError, match="custody is unsafe"):
        TPM2ToolsNvCounter(
            0x01500025,
            lock_path=private / "counter.lock",
        )


def test_counter_temp_directory_rejects_untrusted_ancestor(tmp_path):
    untrusted = tmp_path / "untrusted"
    private = untrusted / "private"
    private.mkdir(parents=True, mode=0o700)
    untrusted.chmod(0o770)
    lock_dir = tmp_path / "lock"
    lock_dir.mkdir(mode=0o700)

    with pytest.raises(ValueError, match="custody is unsafe"):
        TPM2ToolsNvCounter(
            0x01500026,
            lock_path=lock_dir / "counter.lock",
            temp_dir=private,
        )


def test_counter_lock_rejects_symlink(tmp_path):
    target = tmp_path / "target"
    target.write_text("do not open")
    lock = tmp_path / "counter.lock"
    lock.symlink_to(target)
    with pytest.raises(ValueError, match="not a symlink"):
        TPM2ToolsNvCounter(0x1500016, lock_path=lock)
    assert target.read_text() == "do not open"


@pytest.mark.skipif(not all(shutil.which(x) for x in (
    "swtpm", "tpm2_startup", "tpm2_nvdefine", "tpm2_nvread",
    "tpm2_nvincrement",
)), reason="swtpm/tpm2-tools not installed")
def test_swtpm_nv_counter_read_increment_and_reopen(tmp_path):
    swtpm = shutil.which("swtpm")
    tpm2_startup = shutil.which("tpm2_startup")
    nvdefine = shutil.which("tpm2_nvdefine")
    nvincrement = shutil.which("tpm2_nvincrement")
    state = tmp_path / "swtpm-state"
    state.mkdir(mode=0o700)
    while True:
        port = _free_port()
        control_port = port + 1
        if control_port < 65536:
            try:
                with socket.socket() as probe:
                    probe.bind(("127.0.0.1", control_port))
                break
            except OSError:
                continue
    tcti = f"swtpm:host=127.0.0.1,port={port}"
    env = dict(os.environ, TPM2TOOLS_TCTI=tcti)
    process = subprocess.Popen(
        [
            swtpm, "socket", "--tpm2", "--tpmstate", f"dir={state}",
            "--server", f"type=tcp,port={port},bindaddr=127.0.0.1",
            "--ctrl", f"type=tcp,port={control_port},bindaddr=127.0.0.1",
            "--flags", "not-need-init",
        ],
        env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if process.poll() is not None:
                pytest.fail("swtpm exited before accepting connections")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=.1):
                    break
            except OSError:
                time.sleep(.05)
        else:
            pytest.fail("swtpm did not become ready")
        _run(tpm2_startup, ["-c"], env)
        index = 0x1500016
        _run(nvdefine, [
            "-C", "o", "-s", "8", "-a",
            "ownerread|ownerwrite|nt=counter", hex(index),
        ], env)
        # TPM2_NV_Counter is uninitialized until the first NV_Increment.
        _run(nvincrement, ["-C", "o", hex(index)], env)
        counter = TPM2ToolsNvCounter(
            index, lock_path=tmp_path / "counter.lock",
            tcti=tcti, temp_dir=tmp_path,
        )
        assert counter.read() == 1
        assert counter.increment_if(1) == 2
        assert stat.S_IMODE(counter.lock_path.stat().st_mode) == 0o600
        assert TPM2ToolsNvCounter(
            index, lock_path=counter.lock_path, tcti=tcti, temp_dir=tmp_path,
        ).read() == 2
        with pytest.raises(WitnessCounterError, match="compare failed"):
            counter.increment_if(1)
        assert counter.read() == 2

        root = tmp_path / "witness-authority"
        base = SQLiteWitnessAuthority.provision(root)
        anchored = TPMAnchoredSQLiteWitnessAuthority(base, counter, counter_baseline=2)
        checkpoint_id = "swtpm-anchored-checkpoint"
        identity = "a" * 64
        anchored.register_scope(checkpoint_id, 1, identity)
        binding = WitnessBinding(
            checkpoint_id, 1, anchored.public_key, anchored,
            require_tpm_anchor=True,
        )
        backup = tmp_path / "witness-before-advance.sqlite3"
        shutil.copyfile(base.db_path, backup)
        proposed = {"sequence": 1, "checksum": "b" * 64}
        binding.advance(identity, None, proposed)
        assert counter.read() == 3
        assert binding.read(identity) == proposed
        shutil.copyfile(backup, base.db_path)
        reopened = SQLiteWitnessAuthority(root, allow_tpm_guard=True)
        with pytest.raises(ValueError, match="counter/database mismatch"):
            TPMAnchoredSQLiteWitnessAuthority(reopened, counter)
    finally:
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)


def _fake_counter_tools(tmp_path, *, initial=7, fail_after_increment=False):
    state = tmp_path / "counter-state.bin"
    state.write_bytes(initial.to_bytes(8, "big"))
    log = tmp_path / "counter-commands.log"
    nvread = tmp_path / "fake-tpm2-nvread"
    nvincrement = tmp_path / "fake-tpm2-nvincrement"
    nvread.write_text(
        "#!" + sys.executable + "\n"
        "import pathlib,sys\n"
        f"state=pathlib.Path({str(state)!r})\n"
        f"log=pathlib.Path({str(log)!r})\n"
        "args=sys.argv[1:]\n"
        "log.open('a').write('READ '+' '.join(args)+'\\n')\n"
        "out=pathlib.Path(args[args.index('-o')+1])\n"
        "out.write_bytes(state.read_bytes())\n"
    )
    nvincrement.write_text(
        "#!" + sys.executable + "\n"
        "import pathlib,sys\n"
        f"state=pathlib.Path({str(state)!r})\n"
        f"log=pathlib.Path({str(log)!r})\n"
        "args=sys.argv[1:]\n"
        "log.open('a').write('INCREMENT '+' '.join(args)+'\\n')\n"
        "value=int.from_bytes(state.read_bytes(),'big')+1\n"
        "state.write_bytes(value.to_bytes(8,'big'))\n"
        + ("sys.exit(9)\n" if fail_after_increment else "")
    )
    nvread.chmod(0o700)
    nvincrement.chmod(0o700)
    return nvread, nvincrement, state, log


def test_tpm2tools_counter_uses_index_auth_without_owner_hierarchy(tmp_path):
    auth_dir = tmp_path / "index-auth"
    auth_dir.mkdir(mode=0o700)
    auth = auth_dir / "counter.auth"
    auth.write_bytes(b"private-index-auth")
    auth.chmod(0o600)
    nvread, nvincrement, state, log = _fake_counter_tools(tmp_path, initial=17)
    counter = TPM2ToolsNvCounter(
        0x01500023,
        lock_path=tmp_path / "counter.lock",
        tcti="device:/dev/tpmrm0",
        index_auth_file=auth,
        tpm2_nvread=str(nvread),
        tpm2_nvincrement=str(nvincrement),
        temp_dir=tmp_path,
    )
    assert counter.read() == 17
    assert counter.increment_if(17) == 18
    assert counter.read() == 18
    commands = log.read_text()
    assert "-P file:" + str(auth) in commands
    assert "-C o" not in commands
    assert "0x1500023" in commands
    assert state.read_bytes() == (18).to_bytes(8, "big")


def test_tpm2tools_counter_lost_increment_ack_is_reconciled_by_read(tmp_path):
    auth_dir = tmp_path / "index-auth"
    auth_dir.mkdir(mode=0o700)
    auth = auth_dir / "counter.auth"
    auth.write_bytes(b"private-index-auth")
    auth.chmod(0o600)
    nvread, nvincrement, state, _ = _fake_counter_tools(
        tmp_path, initial=4, fail_after_increment=True
    )
    counter = TPM2ToolsNvCounter(
        0x01500024,
        lock_path=tmp_path / "counter.lock",
        index_auth_file=auth,
        tpm2_nvread=str(nvread),
        tpm2_nvincrement=str(nvincrement),
        temp_dir=tmp_path,
    )
    with pytest.raises(WitnessCounterError, match="rejected"):
        counter.increment_if(4)
    assert counter.read() == 5
    assert state.read_bytes() == (5).to_bytes(8, "big")


def test_plain_sqlite_witness_refuses_tpm_guard_downgrade(tmp_path):
    root = tmp_path / "guarded-authority"
    base = SQLiteWitnessAuthority.provision(root)

    class Counter:
        def __init__(self):
            self.value = 1

        def read(self):
            return self.value

        def increment_if(self, expected):
            if self.value != expected:
                raise WitnessCounterError("compare failed")
            self.value += 1
            return self.value

    anchored = TPMAnchoredSQLiteWitnessAuthority(
        base, Counter(), counter_baseline=1
    )
    assert anchored.public_key == base.public_key
    with pytest.raises(ValueError, match="downgrade refused"):
        SQLiteWitnessAuthority(root)
    reopened = SQLiteWitnessAuthority(root, allow_tpm_guard=True)
    TPMAnchoredSQLiteWitnessAuthority(reopened, Counter())
