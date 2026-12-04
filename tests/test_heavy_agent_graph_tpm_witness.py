"""TPM-anchored witness state-machine tests with a deterministic counter double."""
import base64
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from assistx.heavy_agent_graph_witness import (
    SQLiteWitnessAuthority,
    TPMAnchoredSQLiteWitnessAuthority,
    WitnessBinding,
    WitnessCounterError,
)


SQLITE_INTEGER_MAX = (1 << 63) - 1


class CounterDouble:
    def __init__(self, value=1):
        self.value=value
        self.fail_before=False
        self.fail_after=False

    def read(self):
        return self.value

    def increment_if(self, expected):
        if self.value!=expected:
            raise WitnessCounterError("counter compare mismatch")
        if self.fail_before:
            raise WitnessCounterError("injected failure before increment")
        self.value+=1
        if self.fail_after:
            raise WitnessCounterError("injected lost acknowledgement")
        return self.value


def make(tmp_path, *, value=1):
    root=tmp_path/"authority"
    counter=CounterDouble(value)
    base=SQLiteWitnessAuthority.provision(root)
    authority=TPMAnchoredSQLiteWitnessAuthority(
        base,counter,counter_baseline=value)
    checkpoint_id="tpm-anchored-test"
    epoch=1
    identity="a"*64
    authority.register_scope(checkpoint_id,epoch,identity)
    binding=WitnessBinding(checkpoint_id,epoch,authority.public_key,
        authority,require_tpm_anchor=True)
    return root,base,counter,authority,binding,identity


def test_tpm_anchored_authority_advances_global_counter_and_signs_head(tmp_path):
    _,_,counter,authority,binding,identity=make(tmp_path)
    assert binding.read(identity) is None
    proposed={"sequence":1,"checksum":"b"*64}
    binding.advance(identity,None,proposed)
    assert counter.value==2
    assert binding.read(identity)==proposed
    assert authority.public_key==binding.public_key


def test_tpm_anchored_authority_recovers_lost_increment_ack(tmp_path):
    _,_,counter,_,binding,identity=make(tmp_path)
    proposed={"sequence":1,"checksum":"c"*64}
    counter.fail_after=True
    with pytest.raises(ValueError,match="pending intent retained"):
        binding.advance(identity,None,proposed)
    assert counter.value==2
    counter.fail_after=False
    assert binding.read(identity)==proposed
    assert counter.value==2


def test_tpm_anchored_authority_completes_durable_intent_if_increment_never_started(tmp_path):
    _,_,counter,_,binding,identity=make(tmp_path)
    proposed={"sequence":1,"checksum":"d"*64}
    counter.fail_before=True
    with pytest.raises(ValueError,match="pending intent retained"):
        binding.advance(identity,None,proposed)
    assert counter.value==1
    counter.fail_before=False
    assert binding.read(identity)==proposed
    assert counter.value==2


def test_tpm_anchored_authority_detects_database_rollback(tmp_path):
    root,base,counter,_,binding,identity=make(tmp_path)
    backup=tmp_path/"before-advance.sqlite3"
    shutil.copyfile(base.db_path,backup)
    binding.advance(identity,None,{"sequence":1,"checksum":"e"*64})
    assert counter.value==2
    shutil.copyfile(backup,base.db_path)
    reopened=SQLiteWitnessAuthority(root, allow_tpm_guard=True)
    with pytest.raises(ValueError,match="counter/database mismatch"):
        TPMAnchoredSQLiteWitnessAuthority(reopened,counter)


def test_tpm_anchored_authority_rejects_tampered_pending_intent(tmp_path):
    root,base,counter,_,binding,identity=make(tmp_path)
    counter.fail_before=True
    with pytest.raises(ValueError,match="pending intent retained"):
        binding.advance(identity,None,{"sequence":1,"checksum":"f"*64})
    counter.fail_before=False
    db=sqlite3.connect(base.db_path)
    try:
        db.execute("UPDATE witness_tpm_counter_pending SET signature=? WHERE singleton=1",
            (b"x"*64,))
        db.commit()
    finally:
        db.close()
    reopened=SQLiteWitnessAuthority(root, allow_tpm_guard=True)
    with pytest.raises(ValueError,match="pending intent signature invalid"):
        TPMAnchoredSQLiteWitnessAuthority(reopened,counter)


@pytest.mark.parametrize(
    ("crash_point", "exit_code"),
    [("before", 71), ("after", 72)],
)
def test_tpm_witness_recovers_real_process_exit_around_nv_increment(
    tmp_path, crash_point, exit_code,
):
    root, _, counter, _, _, identity = make(tmp_path)
    counter_state = tmp_path / "simulated-tpm-counter"
    counter_state.write_text(str(counter.value), encoding="ascii")
    proposed = {"sequence": 1, "checksum": "9" * 64}
    source_root = Path(__file__).resolve().parents[1] / "src"
    child = r'''
import os
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[4])
from assistx.heavy_agent_graph_witness import (
    SQLiteWitnessAuthority,
    TPMAnchoredSQLiteWitnessAuthority,
    WitnessBinding,
)

root = Path(sys.argv[1])
counter_path = Path(sys.argv[2])
crash_point = sys.argv[3]
identity = sys.argv[5]

def persist_counter(value):
    temporary = counter_path.with_name(counter_path.name + ".next")
    fd = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC,
        0o600,
    )
    try:
        payload = str(value).encode("ascii")
        os.write(fd, payload)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(temporary, counter_path)
    directory_fd = os.open(
        counter_path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
    )
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)

class ProcessExitCounter:
    def read(self):
        return int(counter_path.read_text(encoding="ascii"))

    def increment_if(self, expected):
        current = self.read()
        if current != expected:
            raise ValueError("counter compare mismatch")
        if crash_point == "before":
            os._exit(71)
        persist_counter(current + 1)
        if crash_point == "after":
            os._exit(72)
        return current + 1

base = SQLiteWitnessAuthority(root, allow_tpm_guard=True)
authority = TPMAnchoredSQLiteWitnessAuthority(base, ProcessExitCounter())
binding = WitnessBinding(
    "tpm-anchored-test",
    1,
    authority.public_key,
    authority,
    require_tpm_anchor=True,
)
binding.advance(identity, None, {"sequence": 1, "checksum": "9" * 64})
'''
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            child,
            str(root),
            str(counter_state),
            crash_point,
            str(source_root),
            identity,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == exit_code, completed.stderr

    class RestartCounter:
        def read(self):
            return int(counter_state.read_text(encoding="ascii"))

        def increment_if(self, expected):
            current = self.read()
            if current != expected:
                raise ValueError("counter compare mismatch")
            temporary = counter_state.with_name(counter_state.name + ".next")
            fd = os.open(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC,
                0o600,
            )
            try:
                os.write(fd, str(current + 1).encode("ascii"))
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(temporary, counter_state)
            directory_fd = os.open(
                counter_state.parent,
                os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC,
            )
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
            return current + 1

    reopened = SQLiteWitnessAuthority(root, allow_tpm_guard=True)
    recovered = TPMAnchoredSQLiteWitnessAuthority(reopened, RestartCounter())
    binding = WitnessBinding(
        "tpm-anchored-test",
        1,
        recovered.public_key,
        recovered,
        require_tpm_anchor=True,
    )
    assert binding.read(identity) == proposed
    assert RestartCounter().read() == 2

    db = sqlite3.connect(reopened.db_path)
    try:
        pending = db.execute(
            "SELECT COUNT(*) FROM witness_tpm_counter_pending"
        ).fetchone()[0]
        counter_value = db.execute(
            "SELECT counter_value FROM witness_tpm_counter_state WHERE singleton=1"
        ).fetchone()[0]
    finally:
        db.close()
    assert pending == 0
    assert counter_value == 2



@pytest.mark.parametrize("divergent_counter", [0, 3])
def test_tpm_pending_intent_holds_on_counter_rollback_or_multi_step_advance(
    tmp_path, divergent_counter,
):
    root, base, counter, _, binding, identity = make(tmp_path)
    proposed = {"sequence": 1, "checksum": "8" * 64}
    counter.fail_before = True
    with pytest.raises(ValueError, match="pending intent retained"):
        binding.advance(identity, None, proposed)
    assert counter.value == 1

    # The pending intent permits exactly two states: the old counter (so the
    # increment can be completed) or old+1 (so SQLite can be finalized).
    # A rollback or a multi-step advance is neither state and must remain HOLD.
    counter.fail_before = False
    counter.value = divergent_counter
    with pytest.raises(
        ValueError,
        match="counter does not match the pending intent's old or next value",
    ):
        binding.read(identity)
    assert counter.value == divergent_counter

    db = sqlite3.connect(base.db_path)
    try:
        pending = db.execute(
            "SELECT COUNT(*) FROM witness_tpm_counter_pending"
        ).fetchone()[0]
        state = db.execute(
            "SELECT counter_value FROM witness_tpm_counter_state WHERE singleton=1"
        ).fetchone()[0]
        heads = db.execute("SELECT COUNT(*) FROM witness_heads").fetchone()[0]
    finally:
        db.close()
    assert pending == 1
    assert state == 1
    assert heads == 0



def test_tpm_counter_uses_last_sqlite_integer_value_once_then_holds(tmp_path):
    _, base, counter, _, binding, identity = make(
        tmp_path, value=SQLITE_INTEGER_MAX - 1
    )
    first = {"sequence": 1, "checksum": "1" * 64}
    binding.advance(identity, None, first)
    assert counter.value == SQLITE_INTEGER_MAX
    assert binding.read(identity) == first

    second = {"sequence": 2, "checksum": "2" * 64}
    with pytest.raises(ValueError, match="exhausted SQLite INTEGER range"):
        binding.advance(identity, first, second)
    assert counter.value == SQLITE_INTEGER_MAX

    db = sqlite3.connect(base.db_path)
    try:
        state = db.execute(
            "SELECT counter_value FROM witness_tpm_counter_state WHERE singleton=1"
        ).fetchone()[0]
        pending = db.execute(
            "SELECT COUNT(*) FROM witness_tpm_counter_pending"
        ).fetchone()[0]
        head = db.execute(
            "SELECT sequence,checksum FROM witness_heads WHERE checkpoint_id=?",
            ("tpm-anchored-test",),
        ).fetchone()
    finally:
        db.close()
    assert state == SQLITE_INTEGER_MAX
    assert pending == 0
    assert head == (1, "1" * 64)


@pytest.mark.parametrize(
    "baseline",
    [SQLITE_INTEGER_MAX + 1, (1 << 64) - 1],
)
def test_tpm_guard_rejects_baseline_outside_sqlite_integer_range(
    tmp_path, baseline,
):
    root = tmp_path / "authority"
    base = SQLiteWitnessAuthority.provision(root)
    counter = CounterDouble(baseline)
    with pytest.raises(ValueError, match="counter baseline outside SQLite INTEGER range"):
        TPMAnchoredSQLiteWitnessAuthority(
            base, counter, counter_baseline=baseline
        )

    db = sqlite3.connect(base.db_path)
    try:
        tables = {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
    finally:
        db.close()
    assert "witness_tpm_counter_state" not in tables
    assert "witness_tpm_counter_pending" not in tables


def test_tpm_guard_rejects_hardware_counter_outside_sqlite_integer_range(tmp_path):
    root = tmp_path / "authority"
    base = SQLiteWitnessAuthority.provision(root)
    counter = CounterDouble(SQLITE_INTEGER_MAX + 1)
    with pytest.raises(ValueError, match="outside SQLite INTEGER range"):
        TPMAnchoredSQLiteWitnessAuthority(
            base, counter, counter_baseline=SQLITE_INTEGER_MAX
        )


def test_tpm_guard_holds_on_non_integer_sqlite_counter_state(tmp_path):
    _, base, counter, _, binding, identity = make(tmp_path)
    db = sqlite3.connect(base.db_path)
    try:
        db.execute(
            "UPDATE witness_tpm_counter_state SET counter_value=1.5 WHERE singleton=1"
        )
        db.commit()
    finally:
        db.close()

    with pytest.raises(
        ValueError, match="counter state outside SQLite INTEGER range"
    ):
        binding.read(identity)
    assert counter.value == 1

    db = sqlite3.connect(base.db_path)
    try:
        state = db.execute(
            "SELECT counter_value FROM witness_tpm_counter_state WHERE singleton=1"
        ).fetchone()[0]
        pending = db.execute(
            "SELECT COUNT(*) FROM witness_tpm_counter_pending"
        ).fetchone()[0]
        heads = db.execute("SELECT COUNT(*) FROM witness_heads").fetchone()[0]
    finally:
        db.close()
    assert state == 1.5
    assert pending == 0
    assert heads == 0


def test_tpm_pending_intent_rejects_sqlite_head_sequence_overflow(tmp_path):
    _, base, counter, authority, binding, identity = make(tmp_path)
    expected = {"sequence": SQLITE_INTEGER_MAX, "checksum": "a" * 64}
    proposed = {"sequence": SQLITE_INTEGER_MAX + 1, "checksum": "b" * 64}
    payload = {
        "schema": "graph-checkpoint-tpm-pending.v1",
        "old_counter": 1,
        "new_counter": 2,
        "checkpoint_id": "tpm-anchored-test",
        "epoch": 1,
        "identity_sha256": identity,
        "expected": expected,
        "proposed": proposed,
    }
    raw = json.dumps(
        payload, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    signature = authority._private_key.sign(raw)

    db = sqlite3.connect(base.db_path)
    try:
        db.execute(
            "INSERT INTO witness_heads VALUES(?,?,?,?,?)",
            (
                "tpm-anchored-test",
                1,
                identity,
                SQLITE_INTEGER_MAX,
                "a" * 64,
            ),
        )
        db.execute(
            "INSERT INTO witness_tpm_counter_pending VALUES(1,?,?)",
            (raw, signature),
        )
        db.commit()
    finally:
        db.close()

    with pytest.raises(ValueError, match="TPM pending proposed head invalid"):
        binding.read(identity)
    assert counter.value == 1

    db = sqlite3.connect(base.db_path)
    try:
        pending = db.execute(
            "SELECT COUNT(*) FROM witness_tpm_counter_pending"
        ).fetchone()[0]
        state = db.execute(
            "SELECT counter_value FROM witness_tpm_counter_state WHERE singleton=1"
        ).fetchone()[0]
        head = db.execute(
            "SELECT sequence,checksum FROM witness_heads WHERE checkpoint_id=?",
            ("tpm-anchored-test",),
        ).fetchone()
    finally:
        db.close()
    assert pending == 1
    assert state == 1
    assert head == (SQLITE_INTEGER_MAX, "a" * 64)



def test_tpm_guard_does_not_trust_increment_adapter_return_value(tmp_path):
    _, base, counter, authority, binding, identity = make(tmp_path)

    class NonIncrementingCounter:
        def read(self):
            return counter.read()

        def increment_if(self, expected):
            if self.read() != expected:
                raise WitnessCounterError("counter compare mismatch")
            # Simulate a faulty adapter claiming success without an NV write.
            return expected + 1

    authority.counter = NonIncrementingCounter()
    with pytest.raises(
        ValueError,
        match="counter does not match the pending intent's old or next value",
    ):
        binding.advance(
            identity, None, {"sequence": 1, "checksum": "c" * 64}
        )
    assert counter.value == 1

    db = sqlite3.connect(base.db_path)
    try:
        pending = db.execute(
            "SELECT COUNT(*) FROM witness_tpm_counter_pending"
        ).fetchone()[0]
        state = db.execute(
            "SELECT counter_value FROM witness_tpm_counter_state WHERE singleton=1"
        ).fetchone()[0]
        heads = db.execute("SELECT COUNT(*) FROM witness_heads").fetchone()[0]
    finally:
        db.close()
    assert pending == 1
    assert state == 1
    assert heads == 0



def test_tpm_guard_holds_on_extra_counter_state_row(tmp_path):
    _, base, counter, _, binding, identity = make(tmp_path)
    db = sqlite3.connect(base.db_path)
    try:
        db.execute("PRAGMA ignore_check_constraints=ON")
        db.execute(
            "INSERT INTO witness_tpm_counter_state VALUES(2,1)"
        )
        db.commit()
    finally:
        db.close()

    with pytest.raises(
        ValueError, match="counter state row cardinality or singleton invalid"
    ):
        binding.read(identity)
    assert counter.value == 1


def test_tpm_guard_holds_on_unrecognized_pending_singleton(tmp_path):
    _, base, counter, _, binding, identity = make(tmp_path)
    db = sqlite3.connect(base.db_path)
    try:
        db.execute("PRAGMA ignore_check_constraints=ON")
        db.execute(
            "INSERT INTO witness_tpm_counter_pending VALUES(2,?,?)",
            (b"not-a-signed-intent", b"x" * 64),
        )
        db.commit()
    finally:
        db.close()

    with pytest.raises(
        ValueError, match="pending intent row cardinality or singleton invalid"
    ):
        binding.read(identity)
    assert counter.value == 1

    db = sqlite3.connect(base.db_path)
    try:
        pending_rows = db.execute(
            "SELECT singleton FROM witness_tpm_counter_pending"
        ).fetchall()
        state = db.execute(
            "SELECT counter_value FROM witness_tpm_counter_state WHERE singleton=1"
        ).fetchone()[0]
        heads = db.execute("SELECT COUNT(*) FROM witness_heads").fetchone()[0]
    finally:
        db.close()
    assert pending_rows == [(2,)]
    assert state == 1
    assert heads == 0



def test_tpm_guard_rechecks_schema_shape_on_each_recovery(tmp_path):
    _, base, counter, _, binding, identity = make(tmp_path)
    db = sqlite3.connect(base.db_path)
    try:
        db.execute(
            "ALTER TABLE witness_tpm_counter_pending "
            "RENAME TO witness_tpm_counter_pending_old"
        )
        db.execute(
            "CREATE TABLE witness_tpm_counter_pending ("
            "singleton INTEGER PRIMARY KEY CHECK(singleton=1), "
            "payload TEXT NOT NULL, signature BLOB NOT NULL)"
        )
        db.execute("DROP TABLE witness_tpm_counter_pending_old")
        db.commit()
    finally:
        db.close()

    with pytest.raises(ValueError, match="TPM witness guard schema mismatch"):
        binding.read(identity)
    assert counter.value == 1

def test_tpm_counter_ahead_without_pending_intent_is_rollback_hold(tmp_path):
    _,_,counter,authority,binding,identity=make(tmp_path)
    counter.value+=1
    with pytest.raises(ValueError,match="counter/database mismatch"):
        binding.read(identity)


def test_software_witness_refuses_tpm_capability_claim(tmp_path):
    base=SQLiteWitnessAuthority.provision(tmp_path/"plain")
    base.register_scope("plain-checkpoint",1,"1"*64)
    binding=WitnessBinding("plain-checkpoint",1,base.public_key,base,
        require_tpm_anchor=True)
    with pytest.raises(ValueError,match="TPM hardware anchor is required"):
        binding.read("1"*64)


def test_tpm_witness_refuses_unanchored_scope_claim(tmp_path):
    _,_,_,authority,_,identity=make(tmp_path)
    scope={"checkpoint_id":"tpm-anchored-test","epoch":1,
        "key_sha256":__import__("hashlib").sha256(authority.public_key).hexdigest(),
        "tpm_anchor":False}
    with pytest.raises(ValueError,match="TPM hardware anchor is required"):
        authority.read(scope,identity,"1"*64)