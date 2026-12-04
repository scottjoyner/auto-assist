from copy import deepcopy
from dataclasses import replace
import time
import pytest
from assistx.heavy_agent_budget import Budget,BudgetPin,BudgetHold
from assistx.heavy_agent_capacity import Profile
from assistx.heavy_agent_supervisor import Work,Planned,Completion
from assistx.heavy_agent_fleet_usage import Source,aggregate,UsageHold

P=Profile("p","model",65536,32768,2,1000,99,100,5.,10.,True,True,True,"isolated")
W=Planned(Work("a","engineering","private prompt",512),1000)
def setup(root,node,receipt):
    root.mkdir(mode=0o700)
    b=Budget(root,BudgetPin("a"*64,10000,3),initialize=True)
    b.wrap(lambda p,w,d:Completion("a","p","model","private answer",1000,50,True,"stop",receipt,20))(P,W,time.monotonic()+5)
    b.reserve(P,W)
    e=b.export_usage()
    s=Source(e["ledger_id"],e["contract_sha256"],((e["records"][0]["profile_sha256"],node),))
    return b,s,e
def report(s,e,**kw):
    now=int(time.time()*1000)+100
    return aggregate(s,e,start_ms=now-10000,end_ms=min(x["observed_at_ms"] for x in e),now_ms=now,**kw)
def test_real_ledger_aggregation_and_no_raw_content(tmp_path):
    b,s,e=setup(tmp_path/"a","deathstar","receipt-a")
    second,t,f=setup(tmp_path/"b","x1-370","receipt-b")
    # Collect both snapshots after both calls; a common reporting cutoff
    # must not include activity later than the earliest source observation.
    time.sleep(.01)
    e,f=b.export_usage(),second.export_usage()
    r=report([s,t],[e,f])
    assert r["status"]=="complete_inventory"
    assert r["observed_totals"]["outstanding_reserved_tokens_as_of_snapshot"]==3024
    assert r["observed_totals"]["prompt_tokens"]==2000
    assert r["observed_totals"]["reasoning_tokens"]==40
    assert r["observed_totals"]["verified_final_tokens"]==0
    assert "private" not in repr(e) and "receipt-a" not in repr(e)
    with pytest.raises(BudgetHold):b.export_usage(limit=1)
def test_missing_and_stale_are_partial(tmp_path):
    _,s,e=setup(tmp_path/"a","deathstar","a")
    _,t,f=setup(tmp_path/"b","x1-370","b")
    r=report([s,t],[e])
    assert r["status"]=="partial" and r["missing_ledgers"]==[t.ledger_id]
    assert r["node_coverage"]["deathstar"]["complete"]
    assert not r["node_coverage"]["x1-370"]["complete"]
    r=aggregate([s],[e],start_ms=e["observed_at_ms"]-1000,end_ms=e["observed_at_ms"],
                now_ms=e["observed_at_ms"]+1000,max_age_ms=1)
    assert r["status"]=="partial" and r["stale_ledgers"]==[s.ledger_id]
def test_duplicate_ledger_and_cross_ledger_receipt_rejected(tmp_path):
    _,s,e=setup(tmp_path/"a","deathstar","same")
    _,t,f=setup(tmp_path/"b","x1-370","same")
    with pytest.raises(UsageHold):report([s],[e,e])
    with pytest.raises(UsageHold):report([s,t],[e,f])
def test_invalid_counts_or_profile_rejected(tmp_path):
    _,s,e=setup(tmp_path/"a","deathstar","a")
    for key,value in (("profile_sha256","b"*64),("charged",0),("reserved_at_ms",True)):
        bad=deepcopy(e);bad["records"][0][key]=value
        with pytest.raises(UsageHold):report([s],[bad])
