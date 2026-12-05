import hashlib
import os
import shutil
import stat
import sys
from pathlib import Path

import pytest

from assistx.heavy_agent_graph_tpm import (
    TPM2NVExtendGuard,
    TPMAdvanceAmbiguous,
    TPMGuardError,
)


def _fake_tools(tmp_path, *, fail_after_extend=False, timeout=False, wrong_read=False):
    state = tmp_path / "nv-state"
    state.write_bytes(b"\0" * 32)
    log = tmp_path / "argv.log"
    read = tmp_path / "tpm2_nvread"
    extend = tmp_path / "tpm2_nvextend"
    read.write_text(
        "#!" + sys.executable + "\n"
        "import pathlib,sys\n"
        f"state=pathlib.Path({str(state)!r})\n"
        f"log=pathlib.Path({str(log)!r})\n"
        "log.open('a').write('READ '+' '.join(sys.argv[1:])+'\\\\n')\n"
        "data=state.read_bytes()\n"
        + ("sys.stdout.buffer.write(data[:-1])\n" if wrong_read
           else "sys.stdout.buffer.write(data)\n")
    )
    extend.write_text(
        "#!" + sys.executable + "\n"
        "import hashlib,pathlib,sys,time\n"
        f"state=pathlib.Path({str(state)!r})\n"
        f"log=pathlib.Path({str(log)!r})\n"
        "log.open('a').write('EXTEND '+' '.join(sys.argv[1:])+'\\\\n')\n"
        "event=sys.stdin.buffer.read()\n"
        "old=state.read_bytes()\n"
        "state.write_bytes(hashlib.sha256(old+event).digest())\n"
        + ("time.sleep(1.0)\n" if timeout else "")
        + ("sys.exit(9)\n" if fail_after_extend else "")
    )
    read.chmod(0o700)
    extend.chmod(0o700)
    return read, extend, state, log


def _guard(tmp_path, **tool_options):
    secure = tmp_path / "secure"
    secure.mkdir(mode=0o700)
    auth = secure / "nv.auth"
    auth.write_bytes(b"private-index-auth")
    auth.chmod(0o600)
    read, extend, state, log = _fake_tools(tmp_path, **tool_options)
    return TPM2NVExtendGuard(
        0x01500042, auth_file=auth, read_tool=read,
        extend_tool=extend, timeout_seconds=0.1 if tool_options.get("timeout") else 2.0,
    ), state, log


def test_tpm_nv_extend_adapter_reads_and_extends_digest(tmp_path):
    guard, state, log = _guard(tmp_path)
    initial = guard.read_digest()
    event = hashlib.sha256(b"checkpoint event").digest()
    expected = hashlib.sha256(initial + event).digest()
    assert guard.extend_digest(event) == expected
    assert guard.read_digest() == expected
    commands = log.read_text()
    assert "READ -T device:/dev/tpmrm0 -P file:" in commands
    assert "EXTEND -T device:/dev/tpmrm0 -P file:" in commands
    assert "-i- 0x01500042" in commands
    assert state.read_bytes() == expected


def test_tpm_extend_command_error_after_commit_is_reconciled_by_read(tmp_path):
    guard, state, _ = _guard(tmp_path, fail_after_extend=True)
    event = hashlib.sha256(b"committed before tool error").digest()
    expected = hashlib.sha256(b"\0" * 32 + event).digest()
    assert guard.extend_digest(event) == expected
    assert state.read_bytes() == expected


def test_tpm_extend_timeout_after_commit_is_reconciled_by_read(tmp_path):
    guard, state, _ = _guard(tmp_path, timeout=True)
    event = hashlib.sha256(b"committed before timeout").digest()
    expected = hashlib.sha256(b"\0" * 32 + event).digest()
    assert guard.extend_digest(event) == expected
    assert state.read_bytes() == expected


def test_tpm_extend_failure_without_commit_is_ambiguous_not_retried(tmp_path):
    guard, state, _ = _guard(tmp_path)
    guard.extend_tool = str(_write_failing_tool(tmp_path))
    before = guard.read_digest()
    with pytest.raises(TPMAdvanceAmbiguous):
        guard.extend_digest(hashlib.sha256(b"not applied").digest())
    assert guard.read_digest() == before


def _write_failing_tool(tmp_path):
    tool = tmp_path / "fail-extend"
    tool.write_text("#!" + sys.executable + "\nimport sys\nsys.exit(4)\n")
    tool.chmod(0o700)
    return tool


def test_tpm_read_rejects_wrong_digest_size(tmp_path):
    guard, _, _ = _guard(tmp_path, wrong_read=True)
    with pytest.raises(TPMGuardError, match="exactly 32 bytes"):
        guard.read_digest()


@pytest.mark.parametrize(
    "index", [0, 1, 0x00FFFFFF, 0x014FFFFF, 0x01600000, 0x02000000, True]
)
def test_tpm_index_must_be_in_dedicated_application_range(tmp_path, index):
    guard, _, _ = _guard(tmp_path)
    with pytest.raises(ValueError, match="dedicated application range"):
        TPM2NVExtendGuard(
            index, auth_file=guard.auth_file,
            read_tool=guard.read_tool, extend_tool=guard.extend_tool,
        )


def test_tpm_auth_file_rejects_symlink_and_weak_permissions(tmp_path):
    guard, _, _ = _guard(tmp_path)
    link = tmp_path / "auth-link"
    link.symlink_to(guard.auth_file)
    with pytest.raises(ValueError, match="not a symlink"):
        TPM2NVExtendGuard(
            0x01500042, auth_file=link,
            read_tool=guard.read_tool, extend_tool=guard.extend_tool,
        )
    weak_dir = tmp_path / "weak"
    weak_dir.mkdir(mode=0o755)
    weak_dir.chmod(0o755)
    auth = weak_dir / "auth"
    auth.write_bytes(b"secret")
    auth.chmod(0o600)
    with pytest.raises(ValueError, match="not private"):
        TPM2NVExtendGuard(
            0x01500042, auth_file=auth,
            read_tool=guard.read_tool, extend_tool=guard.extend_tool,
        )


def test_tpm_adapter_rejects_bad_event_digest_and_device(tmp_path):
    guard, _, _ = _guard(tmp_path)
    with pytest.raises(ValueError, match="exactly 32 bytes"):
        guard.extend_digest(b"short")
    with pytest.raises(ValueError, match="TPM device"):
        TPM2NVExtendGuard(
            0x01500042, auth_file=guard.auth_file, device="/dev/null",
            read_tool=guard.read_tool, extend_tool=guard.extend_tool,
        )


class _MemoryTPMExtend:
    def __init__(self):
        self.digest = b"\0" * 32
        self.extend_count = 0

    def read_digest(self):
        return self.digest

    def extend_digest(self, event_digest):
        self.digest = hashlib.sha256(self.digest + event_digest).digest()
        self.extend_count += 1
        return self.digest


class _FileBackedTPMExtend:
    """Cross-process fake TPM whose monotonic digest survives worker death."""

    def __init__(self, state_path):
        import fcntl

        self.state_path = Path(state_path)
        self.count_path = Path(str(self.state_path) + ".count")
        self.lock_path = Path(str(self.state_path) + ".lock")
        self._fcntl = fcntl
        for path, payload in ((self.state_path, bytes(32).hex().encode()),
                              (self.count_path, b"0")):
            if not path.exists():
                self._atomic_write(path, payload)
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        os.close(fd)

    @staticmethod
    def _atomic_write(path, payload):
        temporary = Path(str(path) + ".tmp")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC |
                     os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY |
                                os.O_NOFOLLOW)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)

    def read_digest(self):
        return bytes.fromhex(self.state_path.read_text(encoding="ascii"))

    def extend_digest(self, event_digest):
        fd = os.open(self.lock_path, os.O_RDWR | os.O_NOFOLLOW)
        try:
            self._fcntl.flock(fd, self._fcntl.LOCK_EX)
            next_digest = hashlib.sha256(self.read_digest() + event_digest).digest()
            self._atomic_write(self.state_path, next_digest.hex().encode("ascii"))
            count = int(self.count_path.read_text(encoding="ascii")) + 1
            self._atomic_write(self.count_path, str(count).encode("ascii"))
            return next_digest
        finally:
            self._fcntl.flock(fd, self._fcntl.LOCK_UN)
            os.close(fd)

    @property
    def extend_count(self):
        return int(self.count_path.read_text(encoding="ascii"))


def _journal(tmp_path):
    from assistx.heavy_agent_graph_tpm import TPMEventJournal

    state_dir = tmp_path / "journal-private"
    state_dir.mkdir(mode=0o700)
    state_dir.chmod(0o700)
    guard = _MemoryTPMExtend()
    path = state_dir / "witness-events.sqlite3"
    return TPMEventJournal.provision(path, guard), guard, path


@pytest.mark.parametrize(
    "crash_phase,expected_recovered",
    [
        ("after_pending_commit", True),
        ("after_tpm_extend", True),
        ("after_anchor_commit", False),
    ],
)
def test_tpm_event_journal_recovers_every_durable_boundary(
    tmp_path, crash_phase, expected_recovered
):
    from assistx.heavy_agent_graph_tpm import TPMEventJournal

    journal, guard, path = _journal(tmp_path)
    event = b'{"type":"checkpoint_advanced","sequence":1}'

    def crash(phase):
        if phase == crash_phase:
            raise RuntimeError("simulated process death")

    with pytest.raises(RuntimeError, match="simulated process death"):
        journal.append(event, fault_hook=crash)

    recovered = TPMEventJournal(path, guard).verify()
    assert recovered["event_sequence"] == 1
    assert recovered["recovered_pending_event"] is expected_recovered
    assert guard.extend_count == 1
    assert recovered["anchor_digest"] == guard.digest.hex()


@pytest.mark.parametrize(
    "crash_phase,expected_recovered",
    [
        ("after_pending_commit", True),
        ("after_tpm_extend", True),
        ("after_anchor_commit", False),
    ],
)
def test_tpm_event_journal_recovers_after_subprocess_sigkill(
    tmp_path, crash_phase, expected_recovered
):
    import signal
    import subprocess

    from assistx.heavy_agent_graph_tpm import TPMEventJournal

    state_dir = tmp_path / "hard-kill-private"
    state_dir.mkdir(mode=0o700)
    state_dir.chmod(0o700)
    state_path = state_dir / "fake-tpm-anchor"
    guard = _FileBackedTPMExtend(state_path)
    journal_path = state_dir / "witness-events.sqlite3"
    TPMEventJournal.provision(journal_path, guard)

    repo_root = Path(__file__).resolve().parents[1]
    worker = tmp_path / "tpm_journal_hard_kill_worker.py"
    worker.write_text(
        f"""import os, signal, sys
sys.path.insert(0, {str(repo_root / 'src')!r})
sys.path.insert(0, {str(repo_root / 'tests')!r})
from test_heavy_agent_graph_tpm import _FileBackedTPMExtend
from assistx.heavy_agent_graph_tpm import TPMEventJournal
journal = TPMEventJournal(sys.argv[1], _FileBackedTPMExtend(sys.argv[2]))
phase = sys.argv[3]
def terminate_at_boundary(current):
    if current == phase:
        os.kill(os.getpid(), signal.SIGKILL)
journal.append(b'{{"type":"subprocess-crash","sequence":1}}',
               fault_hook=terminate_at_boundary)
""",
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, str(worker), str(journal_path), str(state_path), crash_phase],
        capture_output=True, text=True, timeout=15, check=False,
    )
    assert result.returncode == -signal.SIGKILL, result.stderr

    recovered = TPMEventJournal(journal_path, guard).verify()
    assert recovered["event_sequence"] == 1
    assert recovered["recovered_pending_event"] is expected_recovered
    assert guard.extend_count == 1
    assert recovered["anchor_digest"] == guard.read_digest().hex()


def test_tpm_event_journal_detects_restored_older_database(tmp_path):
    import shutil

    from assistx.heavy_agent_graph_tpm import TPMEventJournal, TPMGuardError

    journal, guard, path = _journal(tmp_path)
    backup = path.parent / "older.sqlite3"
    shutil.copy2(path, backup)
    journal.append(b'{"type":"witness_head","sequence":1}')
    assert guard.extend_count == 1
    shutil.copy2(backup, path)

    restored = TPMEventJournal(path, guard)
    with pytest.raises(TPMGuardError, match="rollback hold"):
        restored.verify()


def test_tpm_event_journal_replays_and_detects_event_tampering(tmp_path):
    import sqlite3

    from assistx.heavy_agent_graph_tpm import TPMEventJournal, TPMGuardError

    journal, guard, path = _journal(tmp_path)
    journal.append(b'{"type":"scope_registered","scope":"one"}')
    journal.append(b'{"type":"witness_head","sequence":1}')
    assert journal.verify()["event_sequence"] == 2
    with sqlite3.connect(path) as db:
        db.execute("DROP TRIGGER journal_events_no_update")
        db.execute("UPDATE journal_events SET event=? WHERE sequence=1",
                   (b'{"type":"scope_registered","scope":"tampered"}',))
    with pytest.raises(TPMGuardError, match="event history integrity"):
        journal.verify()


def test_tpm_event_journal_holds_when_pending_event_and_tpm_diverge(tmp_path):
    from assistx.heavy_agent_graph_tpm import TPMEventJournal, TPMGuardError

    journal, guard, path = _journal(tmp_path)

    def crash(phase):
        if phase == "after_pending_commit":
            raise RuntimeError("stop before TPM")

    with pytest.raises(RuntimeError):
        journal.append(b'{"type":"pending"}', fault_hook=crash)
    guard.digest = b"x" * 32
    with pytest.raises(TPMGuardError, match="neither side"):
        TPMEventJournal(path, guard).verify()


def test_tpm_event_journal_serializes_distinct_process_handles(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from assistx.heavy_agent_graph_tpm import TPMEventJournal

    journal, guard, path = _journal(tmp_path)
    handles = [TPMEventJournal(path, guard) for _ in range(8)]
    events = [f'{{"event":{index}}}'.encode() for index in range(8)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda pair: pair[0].append(pair[1]),
                                zip(handles, events)))
    assert sorted(item["event_sequence"] for item in results) == list(range(1, 9))
    assert journal.verify()["event_sequence"] == 8
    assert guard.extend_count == 8


def test_tpm_event_journal_rejects_empty_or_oversized_events(tmp_path):
    journal, _, _ = _journal(tmp_path)
    with pytest.raises(ValueError, match="1..16384"):
        journal.append(b"")
    with pytest.raises(ValueError, match="1..16384"):
        journal.append(b"x" * (16 * 1024 + 1))


def test_tpm_event_journal_requires_private_database_and_lock(tmp_path):
    from assistx.heavy_agent_graph_tpm import TPMEventJournal, TPMGuardError

    journal, guard, path = _journal(tmp_path)
    lock_path = Path(str(path) + ".lock")
    lock_path.unlink()
    lock_path.symlink_to(path)
    with pytest.raises(TPMGuardError, match="unavailable|unsafe"):
        TPMEventJournal(path, guard)



@pytest.mark.skipif(not all(shutil.which(tool) for tool in (
    "swtpm","tpm2_startup","tpm2_changeauth","tpm2_nvdefine",
    "tpm2_nvextend","tpm2_nvread")), reason="swtpm/tpm2-tools not installed")
def test_swtpm_tpm_extend_journal_authority_and_sqlite_replay(tmp_path):
    import socket
    import subprocess
    import time

    from assistx.heavy_agent_graph_tpm import TPM2NVExtendGuard, TPMEventJournal, TPMEventJournalWitnessAuthority
    from assistx.heavy_agent_graph_witness import SQLiteWitnessAuthority, WitnessBinding

    def free_port():
        with socket.socket() as sock:
            sock.bind(("127.0.0.1",0))
            return sock.getsockname()[1]

    while True:
        port=free_port()
        control=port+1
        if control<65536:
            try:
                with socket.socket() as probe:
                    probe.bind(("127.0.0.1",control))
                break
            except OSError:
                continue

    state=tmp_path/"swtpm-state"
    state.mkdir(mode=0o700)
    secure=tmp_path/"secure"
    secure.mkdir(mode=0o700)
    owner=secure/"owner.auth"
    index_auth=secure/"index.auth"
    owner.write_bytes(b"swtpm-owner-auth")
    index_auth.write_bytes(b"swtpm-index-auth")
    owner.chmod(0o600)
    index_auth.chmod(0o600)
    tcti=f"swtpm:host=127.0.0.1,port={port}"
    env=dict(os.environ,TPM2TOOLS_TCTI=tcti)
    process=subprocess.Popen([shutil.which("swtpm"),"socket","--tpm2",
        "--tpmstate",f"dir={state}","--server",
        f"type=tcp,port={port},bindaddr=127.0.0.1","--ctrl",
        f"type=tcp,port={control},bindaddr=127.0.0.1","--flags","not-need-init"],
        env=env,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)

    def run_tool(tool,args,input_data=None):
        result=subprocess.run([shutil.which(tool),*args],env=env,
            stdin=subprocess.DEVNULL if input_data is None else subprocess.PIPE,
            input=input_data,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
            timeout=10,check=False)
        assert result.returncode==0, result.stderr.decode("utf-8","replace")

    try:
        deadline=time.monotonic()+5
        while time.monotonic()<deadline:
            if process.poll() is not None:
                pytest.fail("swtpm exited before accepting connections")
            try:
                with socket.create_connection(("127.0.0.1",port),timeout=.1):
                    break
            except OSError:
                time.sleep(.05)
        else:
            pytest.fail("swtpm did not become ready")

        run_tool("tpm2_startup",["-c"])
        run_tool("tpm2_changeauth",["-c","o","-p","",f"file:{owner}"])
        index=0x01500023
        run_tool("tpm2_nvdefine",["-C","o","-P",f"file:{owner}",
            "-s","32","-a","authread|authwrite|nt=extend",
            "-p",f"file:{index_auth}",hex(index)])
        genesis_input=tmp_path/"genesis.bin"
        genesis_input.write_bytes(bytes(32))
        run_tool("tpm2_nvextend",["-P",f"file:{index_auth}",
            "-i",str(genesis_input),hex(index)])
        guard=TPM2NVExtendGuard(index,auth_file=index_auth,tcti=tcti)
        genesis=guard.read_digest()
        assert genesis==hashlib.sha256(bytes(64)).digest()

        root=tmp_path/"authority"
        root.mkdir(mode=0o700)
        base=SQLiteWitnessAuthority.provision(root)
        journal=TPMEventJournal.provision(
            root/"graph-checkpoint-tpm-events.sqlite3",guard)
        authority=TPMEventJournalWitnessAuthority(base,journal)
        binding=WitnessBinding("swtpm-checkpoint",1,authority.public_key,
            authority,require_tpm_anchor=True)
        identity="a"*64
        authority.register_scope(binding.checkpoint_id,binding.epoch,identity)
        backup=tmp_path/"before-head.sqlite3"
        shutil.copy2(base.db_path,backup)
        proposed={"sequence":1,"checksum":"b"*64}
        binding.advance(identity,None,proposed)
        assert binding.read(identity)==proposed
        assert journal.verify()["event_sequence"]==2
        shutil.copy2(backup,base.db_path)
        recovered=TPMEventJournalWitnessAuthority(SQLiteWitnessAuthority(root),journal)
        recovered_binding=WitnessBinding(binding.checkpoint_id,binding.epoch,
            recovered.public_key,recovered,require_tpm_anchor=True)
        assert recovered_binding.read(identity)==proposed
    finally:
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)
