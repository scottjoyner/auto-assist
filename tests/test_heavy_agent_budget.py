from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import time
import pytest
from assistx.heavy_agent_budget import Budget,BudgetPin,BudgetHold
from assistx.heavy_agent_capacity import Profile
from assistx.heavy_agent_supervisor import Work,Planned,Completion

P=Profile("p","model",65536,32768,2,1000,99,100,5.,10.,True,True,True)
W=Planned(Work("a","engineering","prompt",512),1000)
PIN=BudgetPin("a"*64,2000,3)

@pytest.fixture
def root(tmp_path):
    tmp_path.chmod(0o700)
    return tmp_path

def reply(p,w,d):
    return Completion(w.work.task_id,p.profile_id,p.model,"answer",w.prompt_tokens,
                      50,True,"stop","receipt-"+w.work.task_id)

def test_reserve_settle_restart(root):
    b=Budget(root,PIN,initialize=True)
    assert b.wrap(reply)(P,W,time.monotonic()+5).answer=="answer"
    b=Budget(root,PIN)
    assert b.snapshot()["charged_tokens"]==1050
    with pytest.raises(BudgetHold,match="exhausted"):b.reserve(P,W)

def test_concurrent_reservation_cannot_oversubscribe(root):
    b=Budget(root,PIN,initialize=True)
    def reserve(_):
        try:return b.reserve(P,W)
        except BudgetHold:return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        ids=list(pool.map(reserve,range(2)))
    assert sum(x is not None for x in ids)==1
    assert b.snapshot()["charged_tokens"]==1512

def test_timeout_and_restart_keep_full_charge(root):
    b=Budget(root,PIN,initialize=True)
    def fail(*_):raise TimeoutError
    with pytest.raises(TimeoutError):b.wrap(fail)(P,W,time.monotonic()+5)
    b=Budget(root,PIN)
    assert b.snapshot()["states"]=={"uncertain":1}
    assert b.snapshot()["charged_tokens"]==1512

def test_interrupted_reservation_not_refunded(root):
    b=Budget(root,PIN,initialize=True)
    b.reserve(P,W)
    assert Budget(root,PIN).snapshot()["states"]=={"reserved":1}
    with pytest.raises(BudgetHold):Budget(root,PIN).reserve(P,W)

def test_replay_never_refunded(root):
    b=Budget(root,replace(PIN,max_tokens=5000),initialize=True)
    b.wrap(reply)(P,W,time.monotonic()+5)
    with pytest.raises(BudgetHold):b.wrap(reply)(P,W,time.monotonic()+5)
    assert b.snapshot()["charged_tokens"]==1050+1512

def test_identity_and_missing_file(root):
    with pytest.raises(BudgetHold):Budget(root,PIN)
    Budget(root,PIN,initialize=True)
    with pytest.raises(BudgetHold):Budget(root,replace(PIN,max_tokens=3000))
    with pytest.raises(FileExistsError):Budget(root,PIN,initialize=True)

@pytest.mark.parametrize("change",[{"completion_tokens":513},{"prompt_tokens":999},
    {"terminal":False},{"reasoning_tokens":1},{"profile_id":"other"}])
def test_invalid_usage_keeps_reservation(root,change):
    b=Budget(root,PIN,initialize=True)
    with pytest.raises(BudgetHold):b.wrap(lambda *args:replace(reply(*args),**change))(P,W,time.monotonic()+5)
    assert b.snapshot()["charged_tokens"]==1512

def test_same_count_changed_prompt_cannot_settle(root):
    b=Budget(root,PIN,initialize=True)
    rid=b.reserve(P,W)
    changed=replace(W,work=replace(W.work,prompt="other!"))
    with pytest.raises(BudgetHold,match="reservation mismatch"):
        b.settle(rid,P,changed,reply(P,changed,0))
    assert b.snapshot()["charged_tokens"]==1512

def test_same_profile_id_changed_capacity_cannot_settle(root):
    b=Budget(root,PIN,initialize=True)
    rid=b.reserve(P,W)
    changed=replace(P,measured_slots=1)
    with pytest.raises(BudgetHold,match="reservation mismatch"):
        b.settle(rid,changed,W,reply(changed,W,0))
    assert b.snapshot()["charged_tokens"]==1512

def test_replaced_ledger_identity_rejected(root):
    b=Budget(root,PIN,initialize=True)
    pin=b.identity
    b.reserve(P,W)
    b.path.rename(root/"original.sqlite3")
    replacement=Budget(root,PIN,initialize=True)
    assert replacement.identity!=pin
    with pytest.raises(BudgetHold):b.snapshot()
    with pytest.raises(BudgetHold):Budget(root,PIN,expected_identity=pin)

def test_deadline_before_reservation_does_not_charge(root):
    b=Budget(root,PIN,initialize=True)
    with pytest.raises(BudgetHold,match="deadline"):
        b.wrap(lambda *_:pytest.fail("dispatch"))(P,W,time.monotonic()-1)
    assert b.snapshot()["calls"]==0

def test_report_separates_measured_reasoning_and_unresolved_charge(root):
    p=replace(P,reasoning_mode="isolated")
    b=Budget(root,replace(PIN,max_tokens=5000),initialize=True)
    b.wrap(lambda *a:replace(reply(*a),reasoning_tokens=20))(p,W,time.monotonic()+5)
    b.reserve(p,W)
    r=Budget(root,b.pin).usage_report()
    assert r["charged_tokens"]==1050+1512
    assert r["unresolved_reserved_tokens"]==1512
    assert r["measured_prompt_tokens"]==1000 and r["measured_completion_tokens"]==50
    assert r["measured_reasoning_tokens"]==20 and r["verified_final_tokens"]==0
    assert r["verified_delivery_calls"]==0
    assert "answer" not in repr(r) and "prompt_sha" not in repr(r)
