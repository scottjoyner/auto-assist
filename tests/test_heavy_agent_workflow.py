from dataclasses import replace
import hashlib
import time
from threading import Barrier
import pytest
from assistx.heavy_agent_context import Assignment,Evidence
from assistx.heavy_agent_capacity import Profile
from assistx.heavy_agent_supervisor import Completion,PlanRejected
from assistx.heavy_agent_task_contract import Contract,Requirement,Observation,EffectAudit
from assistx.heavy_agent_delivery import DeliveryStore,DeliveryHold,Review
from assistx.heavy_agent_workflow import run_workflow

C=Contract("Inspect source and verify test evidence; do not deploy",(
    Requirement("inspect","read","repo","revision","sha-A"),
    Requirement("test","test","repo","tests","pass")),("deploy",))
A=(Assignment("inspect","engineering",("inspect",),("source",),4096),
   Assignment("test","verification",("test",),("test-log",),4096))
P=Profile("candidate","specialist",65536,32768,2,20*2**30,99,100,5.,10.,True,True,True)
def evidence():
    now=int(time.time()*1000)
    return tuple(Evidence(i,"repo","receipt-"+i,(r,),t,hashlib.sha256(t.encode()).hexdigest(),now)
                 for i,r,t in (("source","inspect","sha-A"),("test-log","test","pass")))
def count(p,w):return len(w.prompt.encode())
def reply(p,t,d):
    return Completion(t.work.task_id,p.profile_id,p.model,
        "Full answer "+t.work.task_id+"\n"+"Details "*2000,t.prompt_tokens,2048,True,"stop","slot-"+t.work.task_id)
def review(c,r,a,answer,sha):
    return Review(c.fingerprint,r.requirement_id,a.task_id,sha,"review-"+r.requirement_id,True)
def observe(c,d):
    now=int(time.time()*1000)
    return [Observation(c.fingerprint,r.requirement_id,r.target,r.check_id,"check-"+r.requirement_id,
                        now,"pass",r.expected) for r in c.requirements],EffectAudit(c.fingerprint,"audit",now,(),True)
def invoke(tmp_path,**kwargs):
    tmp_path.chmod(0o700)
    args=dict(contract=C,assignments=A,evidence=evidence(),profiles=[P],count_tokens=count,
        broker=reply,review=review,observe=observe,store=DeliveryStore(tmp_path),
        parallel=2,vram_bytes=32*2**30,reserve_bytes=2*2**30)
    args.update(kwargs)
    return run_workflow(**args)
def test_integrated_parallel_full_delivery(tmp_path):
    barrier=Barrier(2)
    def broker(*args):
        barrier.wait(timeout=3)
        return reply(*args)
    r=invoke(tmp_path,broker=broker)
    assert r["status"]=="verified" and not r["admission_granted"]
    assert len(r["execution"]["contexts"])==2
    sha=r["delivery"]["bundle_sha256"]
    s=DeliveryStore(tmp_path)
    parts=[];offset=0
    while offset is not None:
        page=s.page(sha,C.fingerprint,"inspect",principal="test-principal",grant="test-grant",
                    binding="test-binding",read_if_authorized=lambda *a:a[-1](),offset=offset)
        parts.append(page["text"]);offset=page["next_offset"]
    assert "".join(parts)=="Full answer inspect\n"+"Details "*2000
def test_no_dispatch_if_assignment_gap(tmp_path):
    with pytest.raises(DeliveryHold):
        invoke(tmp_path,assignments=A[:1],broker=lambda *_:pytest.fail("must not dispatch"),parallel=1)
def test_no_dispatch_if_required_context_missing(tmp_path):
    with pytest.raises(PlanRejected):
        invoke(tmp_path,evidence=evidence()[:1],broker=lambda *_:pytest.fail("must not dispatch"))
def test_missing_audit_never_verified(tmp_path):
    r=invoke(tmp_path,observe=lambda *args:(observe(*args)[0],None))
    assert r["status"]=="hold" and "effect_audit_missing_or_incomplete" in r["contract_gate"]["anomalies"]
def test_forbidden_effect_never_verified(tmp_path):
    def bad(*args):
        o,a=observe(*args)
        return o,replace(a,effects=("deploy",))
    r=invoke(tmp_path,observe=bad)
    assert r["status"]=="hold" and "forbidden_effect_observed" in r["contract_gate"]["anomalies"]
def test_review_failure_never_verified(tmp_path):
    r=invoke(tmp_path,review=lambda *_:None)
    assert r["status"]=="hold" and r["contract_gate"]["status"]=="verified"
def test_truncated_worker_never_verified(tmp_path):
    r=invoke(tmp_path,broker=lambda *args:replace(reply(*args),finish_reason="length"))
    assert r["status"]=="hold" and all(x["status"]=="missing" for x in r["requirements"])

def test_workflow_durable_budget(tmp_path):
    from assistx.heavy_agent_budget import Budget,BudgetPin
    tmp_path.chmod(0o700)
    d=tmp_path/"budget";d.mkdir(mode=0o700)
    pin=BudgetPin(C.fingerprint,100000,2)
    budget=Budget(d,pin,initialize=True)
    result=invoke(tmp_path,budget=budget)
    assert result["status"]=="verified"
    assert result["execution"]["budget"]["states"]=={"settled":2}
    resumed=invoke(tmp_path,budget=Budget(d,pin),broker=lambda *_:pytest.fail("budget bypass"))
    assert resumed["status"]=="hold"
    assert resumed["execution"]["budget"]["calls"]==2


def test_checkpointed_workflow_reuses_historical_output(tmp_path):
    from assistx.heavy_agent_checkpoint import Invocation,Checkpoint,plan_digest,run_checkpointed,CheckpointHold
    from assistx.heavy_agent_budget import Budget,BudgetPin
    tmp_path.chmod(0o700)
    bdir=tmp_path/"budget";bdir.mkdir(mode=0o700)
    cdir=tmp_path/"checkpoint";cdir.mkdir(mode=0o700)
    budget=Budget(bdir,BudgetPin(C.fingerprint,100000,2),initialize=True)
    e=evidence()
    options=dict(parallel=2,vram_bytes=32*2**30,reserve_bytes=2*2**30,adapter_sha256="a"*64)
    pin=Invocation("owner","chat","invocation",C.fingerprint,plan_digest(C,A,e,[P],budget,**options))
    c=Checkpoint(cdir,pin,initialize=True)
    args=(lambda _:True,C,A,e,[P],count,reply,review,observe,DeliveryStore(tmp_path))
    result=run_checkpointed(c,*args,budget=budget,**options)
    assert result["status"]=="verified" and not result["reused"]
    calls=budget.snapshot()["calls"]
    reopened=Checkpoint(cdir,pin)
    replay=run_checkpointed(reopened,*args,budget=budget,**options)
    assert replay["status"]=="historical_verified" and replay["reused"] and not replay["fresh_verification"]
    assert replay["delivery"]["bundle_sha256"]==result["delivery"]["bundle_sha256"]
    assert budget.snapshot()["calls"]==calls==2
    with pytest.raises(CheckpointHold):
        run_checkpointed(reopened,lambda _:False,*args[1:],budget=budget,**options)
    with pytest.raises(CheckpointHold):
        run_checkpointed(reopened,*args,budget=budget,**{**options,"adapter_sha256":"b"*64})


def test_checkpoint_plan_binds_actual_budget_ledger(tmp_path):
    from assistx.heavy_agent_checkpoint import plan_digest
    from assistx.heavy_agent_budget import Budget,BudgetPin
    a=tmp_path/"a";a.mkdir(mode=0o700)
    b=tmp_path/"b";b.mkdir(mode=0o700)
    pin=BudgetPin(C.fingerprint,100000,2)
    first=Budget(a,pin,initialize=True);second=Budget(b,pin,initialize=True)
    e=evidence()
    opts=dict(adapter_sha256="a"*64,parallel=2,vram_bytes=32*2**30,reserve_bytes=2*2**30)
    assert plan_digest(C,A,e,[P],first,**opts)!=plan_digest(C,A,e,[P],second,**opts)
    assert plan_digest(C,A,e,[P],first,**opts)==plan_digest(C,A,e,[P],Budget(a,pin),**opts)


def test_verified_usage_link_idempotent_and_exact(tmp_path):
    from assistx.heavy_agent_budget import Budget,BudgetPin,BudgetHold
    tmp_path.chmod(0o700)
    b=Budget(tmp_path,BudgetPin(C.fingerprint,100000,4),initialize=True)
    store=DeliveryStore(tmp_path)
    r=invoke(tmp_path,budget=b)
    sha=r["delivery"]["bundle_sha256"]
    assert b.usage_report()["verified_delivery_calls"]==2
    assert b.usage_report()["verified_final_tokens"]==4096
    b.link_verified_delivery(C,store,sha)
    assert b.usage_report()["verified_delivery_calls"]==2
    changed=store._load(sha)
    changed["sections"][0]["answer"]="altered"
    changed["sections"][0]["answer_sha256"]=hashlib.sha256(b"altered").hexdigest()
    forged=store.put(changed)["bundle_sha256"]
    with pytest.raises(BudgetHold):b.link_verified_delivery(C,store,forged)
    assert b.usage_report()["verified_delivery_calls"]==2


def test_contract_hold_does_not_credit_productive_tokens(tmp_path):
    from assistx.heavy_agent_budget import Budget,BudgetPin,BudgetHold
    tmp_path.chmod(0o700)
    b=Budget(tmp_path,BudgetPin(C.fingerprint,100000,4),initialize=True)
    r=invoke(tmp_path,budget=b,review=lambda *_:None)
    report=b.usage_report()
    assert r["status"]=="hold" and report["verified_delivery_calls"]==0
    assert report["measured_completion_tokens"]==4096
    with pytest.raises(BudgetHold):
        b.link_verified_delivery(C,DeliveryStore(tmp_path),r["delivery"]["bundle_sha256"])
