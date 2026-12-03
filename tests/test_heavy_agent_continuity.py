import hashlib
import os
from dataclasses import replace
import pytest
from assistx.heavy_agent_task_contract import Contract,Requirement
from assistx.heavy_agent_recovery import Step,Outcome,RecoveryRejected
from assistx.heavy_agent_continuity import DurableRecovery

C=Contract("Inspect and edit",(
    Requirement("read","read","repo","health","ok"),
    Requirement("edit","change","repo","diff","ok"),
))
S=(Step("read"),Step("edit",("read",)))
def h(x): return hashlib.sha256(x.encode()).hexdigest()
def result(a,state="verified",receipt=None):
    return Outcome(a,receipt or "r-"+a.attempt_id,state,True)
@pytest.fixture
def private(tmp_path):
    p=tmp_path/"journal"; p.mkdir(mode=0o700); return p

def test_resume_without_replaying_completed_work(private):
    with DurableRecovery(private,C,S) as d:
        a=d.begin("read",h("a")); d.record(result(a))
    with DurableRecovery(private,C,S) as d:
        assert d.snapshot()["ready"]==("edit",)
        with pytest.raises(RecoveryRejected): d.begin("read",h("b"))

def test_interruption_fenced_and_reconciled(private):
    with DurableRecovery(private,C,S) as d:
        d.record(result(d.begin("read",h("a"))))
        a=d.begin("edit",h("b"))
    with DurableRecovery(private,C,S) as d:
        s=d.snapshot()
        assert s["states"]["edit"]=="reconcile"
        assert s["unresolved"][0]["attempt_id"]==a.attempt_id
        assert not s["ready"]
        with pytest.raises(RecoveryRejected):d.begin("edit",h("c"))
        d.reconcile(result(a,"failed_no_effect"))
        with pytest.raises(RecoveryRejected):d.begin("edit",h("b"))
        d.record(result(d.begin("edit",h("c"))))
        assert d.snapshot()["status"]=="ready_for_completion_gate"

def test_wrong_receipt_and_contract(private):
    with DurableRecovery(private,C,S) as d:
        a=d.begin("read",h("a"))
    with DurableRecovery(private,C,S) as d:
        with pytest.raises(RecoveryRejected):d.reconcile(result(replace(a,attempt_id="0"*32)))
        d.reconcile(result(a))
        with pytest.raises(RecoveryRejected):d.reconcile(result(a))
    with pytest.raises(RecoveryRejected): DurableRecovery(private,replace(C,request="different"),S)

def test_exclusive_owner(private):
    with DurableRecovery(private,C,S):
        with pytest.raises(BlockingIOError):DurableRecovery(private,C,S)

def test_unsafe_directory(private):
    private.chmod(0o755)
    with pytest.raises(RecoveryRejected):DurableRecovery(private,C,S)

def test_actual_process_exit_recovery(private):
    pid=os.fork()
    if pid==0:
        try:
            d=DurableRecovery(private,C,S)
            d.begin("read",h("crash"))
            os._exit(0)
        except BaseException:
            os._exit(1)
    _,status=os.waitpid(pid,0)
    assert status==0
    with DurableRecovery(private,C,S) as d:
        assert d.snapshot()["states"]["read"]=="reconcile"
        assert not d.snapshot()["ready"]

def test_existing_blank_database_not_initialized(private):
    path=private/"task.sqlite3"
    path.touch(mode=0o600)
    with pytest.raises(RecoveryRejected):DurableRecovery(private,C,S)
    assert path.stat().st_size==0

def test_existing_only_never_creates_missing_database(private):
    with pytest.raises(RecoveryRejected):DurableRecovery(private,C,S,existing_only=True)
    assert not (private/"task.sqlite3").exists()
