from concurrent.futures import ThreadPoolExecutor
import hashlib
import pytest
from assistx.heavy_agent_task_contract import Contract,Requirement
from assistx.heavy_agent_recovery import Step,Outcome,RecoveryLedger,RecoveryRejected

C=Contract("Inspect, edit, test and inspect another host",(
    Requirement("read","read","repo","health","ok"),
    Requirement("edit","change","repo","diff","ok"),
    Requirement("test","test","repo","tests","ok"),
    Requirement("other","read","other","health","ok"),
))
S=(Step("read"),Step("edit",("read",)),Step("test",("edit",)),Step("other"))
def action(x):return hashlib.sha256(x.encode()).hexdigest()
def begin(l,i,x="one"):return l.begin(i,action(x))
def finish(l,a,state="verified",reconciled=True):
    return l.record(Outcome(a,"r-"+a.attempt_id,state,reconciled))
def test_dependencies_and_completion():
    l=RecoveryLedger(C,S)
    assert l.ready()==("other","read")
    with pytest.raises(RecoveryRejected):begin(l,"test")
    for i in ("read","edit","test","other"):finish(l,begin(l,i))
    assert l.snapshot()["status"]=="ready_for_completion_gate"
def test_corrective_retries_bounded_and_no_duplicate():
    l=RecoveryLedger(C,S)
    finish(l,begin(l,"read"))
    a=begin(l,"edit")
    assert finish(l,a,"failed_no_effect")=="retry"
    with pytest.raises(RecoveryRejected):begin(l,"edit")
    assert finish(l,begin(l,"edit","two"),"failed_effect_known")=="retry"
    assert finish(l,begin(l,"edit","three"),"failed_no_effect")=="exhausted"
    assert "test" not in l.ready()
def test_ambiguous_effect_blocks_conflicting_work():
    l=RecoveryLedger(C,(Step("read"),Step("edit"),Step("test"),Step("other")))
    a=begin(l,"edit")
    assert finish(l,a,"ambiguous",False)=="reconcile"
    assert l.ready()==("other",)
def test_claim_not_verified_without_reconciliation():
    l=RecoveryLedger(C,S)
    assert finish(l,begin(l,"read"),"verified",False)=="reconcile"
def test_concurrent_reservation_prevents_conflict():
    l=RecoveryLedger(C,(Step("read"),Step("edit"),Step("test"),Step("other")))
    def try_start(i):
        try:return begin(l,i)
        except RecoveryRejected:return None
    with ThreadPoolExecutor(max_workers=2) as p:
        results=list(p.map(try_start,("read","edit")))
    assert sum(x is not None for x in results)==1
def test_replayed_outcome():
    l=RecoveryLedger(C,S)
    a=begin(l,"read")
    finish(l,a)
    with pytest.raises(RecoveryRejected):finish(l,a)
def test_cycle():
    with pytest.raises(RecoveryRejected):
        RecoveryLedger(C,(Step("read",("edit",)),Step("edit",("read",)),Step("test"),Step("other")))
def test_total_budget():
    l=RecoveryLedger(C,S,max_total_attempts=1)
    finish(l,begin(l,"read"))
    assert not l.ready()
    assert l.snapshot()["status"]=="incomplete"
