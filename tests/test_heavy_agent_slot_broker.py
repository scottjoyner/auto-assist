import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier, Event

import pytest

from assistx.fleet_resource_slot_ledger import FencedSlotLedger
from assistx.heavy_agent_capacity import Profile
from assistx.heavy_agent_slot_broker import HeavySlotBroker, Terminal
from assistx.heavy_agent_supervisor import Planned, Work
from assistx.lfm3_admitted_runner import AdmissionUnavailable, AdmittedTarget, RuntimePin

P=Profile("profile","model",65536,32768,2,20*2**30,99,100,5.,10.,True,True,True)
W=Planned(Work("job","engineering","synthetic prompt",4096),2000)
def _make_slot_setup(root):
    d=root/"private";d.mkdir(mode=0o700,exist_ok=True)
    db=d/"slots.db";now=int(time.time()*1000)
    with sqlite3.connect(db) as c:
        c.execute("""CREATE TABLE resource_grant (
            id INTEGER PRIMARY KEY,runtime_id TEXT,generation INTEGER,capacity INTEGER,
            owner_receipt_sha256 TEXT,expires_at_ms INTEGER,status TEXT,clock_highwater_ms INTEGER
        )""")
        c.execute("""CREATE TABLE resource_slot (
            slot INTEGER PRIMARY KEY,fence_epoch INTEGER,token_sha256 TEXT,
            task_id TEXT,claim_id TEXT,lease_expires_at_ms INTEGER
        )""")
        c.execute("INSERT INTO resource_grant VALUES (1,'r1',7,2,?,?,'active',?)",("a"*64,now+120000,now))
        c.executemany("INSERT INTO resource_slot VALUES (?,0,NULL,NULL,NULL,0)",[(0,),(1,)])
    db.chmod(0o600)
    l=FencedSlotLedger(db,runtime_id="r1",generation=7,capacity=2,owner_receipt_sha256="a"*64)
    t=AdmittedTarget(RuntimePin("node","r1","m1","sha256:"+"b"*64),"model",7,now+60000)
    return l,d,t

@pytest.fixture
def setup(tmp_path):
    return _make_slot_setup(tmp_path)
def reply(t,call,slot,epoch,planned,deadline):
    return Terminal(call,t.pin.runtime_instance_id,t.generation,slot,epoch,t.provider_model,
                    "specialist answer",planned.prompt_tokens,50,"stop",True,False)
def broker(s,up=reply,authorize=lambda *_:True):
    l,d,t=s
    return HeavySlotBroker(l,d,P,t,authorize,up,resource_guard=lambda _target,_profile:True)
def invoke(b):return b(P,W,time.monotonic()+15)
def test_parallel_distinct_slot_and_release(setup):
    barrier=Barrier(2);slots=[]
    def up(*args):
        slots.append(args[2]);barrier.wait(timeout=5)
        return reply(*args)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(lambda _:invoke(broker(setup,up)),range(2)))
    assert sorted(slots)==[0,1]
    assert len({r.slot_receipt for r in results})==2
    assert not list(setup[1].glob("*.inflight"))
    with sqlite3.connect(setup[0].path) as c:
        assert c.execute("SELECT COUNT(*) FROM resource_slot WHERE token_sha256 IS NOT NULL").fetchone()[0]==0
def test_timeout_fences_after_restart(setup):
    def fail(*args):raise TimeoutError
    with pytest.raises(TimeoutError) as caught:invoke(broker(setup,fail))
    assert not hasattr(caught.value,"pre_dispatch_receipt")
    assert len(list(setup[1].glob("*.inflight")))==1
    with pytest.raises(AdmissionUnavailable,match="unresolved"):invoke(broker(setup,lambda *_:pytest.fail("dispatch")))
def test_wrong_physical_slot_fenced(setup):
    with pytest.raises(AdmissionUnavailable,match="terminal"):
        invoke(broker(setup,lambda *args:replace(reply(*args),slot=1-args[2])))
    assert list(setup[1].glob("*.inflight"))
def test_terminal_reasoning_rejected_but_releases_slot(setup):
    with pytest.raises(AdmissionUnavailable,match="reasoning"):
        invoke(broker(setup,lambda *args:replace(reply(*args),reasoning_present=True)))
    assert not list(setup[1].glob("*.inflight"))
    assert invoke(broker(setup)).answer=="specialist answer"
def test_renewal_during_inference(setup,monkeypatch):
    import assistx.heavy_agent_slot_broker as m
    monkeypatch.setattr(m,"_HEARTBEAT",0.02)
    before=[]
    def up(*args):
        with sqlite3.connect(setup[0].path) as c:
            before.append(c.execute(
                "SELECT lease_expires_at_ms FROM resource_slot WHERE slot=?",(args[2],)
            ).fetchone()[0])
        time.sleep(.10)
        with sqlite3.connect(setup[0].path) as c:
            after=c.execute("SELECT lease_expires_at_ms FROM resource_slot WHERE slot=?",(args[2],)).fetchone()[0]
        assert after>before[0]
        return reply(*args)
    assert invoke(broker(setup,up)).terminal
def test_revocation_during_inference_fences(setup):
    allowed=[True]
    def up(*args):
        allowed[0]=False
        return reply(*args)
    with pytest.raises(AdmissionUnavailable):invoke(broker(setup,up,lambda *_:allowed[0]))
    assert list(setup[1].glob("*.inflight"))
def test_profile_and_context_mismatch_no_dispatch(setup):
    b=broker(setup,lambda *_:pytest.fail("dispatch"))
    with pytest.raises(AdmissionUnavailable):b(replace(P,profile_id="wrong"),W,time.monotonic()+10)
    with pytest.raises(AdmissionUnavailable):b(P,replace(W,prompt_tokens=32000),time.monotonic()+10)
def test_legacy_fence_blocks(setup):
    b=broker(setup,lambda *_:pytest.fail("dispatch"))
    (setup[1]/(b.prefix+".inflight")).write_text("unresolved")
    with pytest.raises(AdmissionUnavailable,match="legacy"):invoke(b)

def test_owner_qualified_isolated_reasoning(setup):
    l,d,t=setup
    p=replace(P,profile_id="isolated-profile",reasoning_mode="isolated")
    seen=[]
    def authorize(target,profile):
        seen.append(profile.reasoning_mode)
        return target==t and profile==p
    def up(*args):
        return replace(reply(*args),reasoning_present=True,reasoning_isolated=True,reasoning_tokens=20)
    b=HeavySlotBroker(l,d,p,t,authorize,up,resource_guard=lambda _target,_profile:True)
    r=b(p,W,time.monotonic()+10)
    assert r.answer=="specialist answer" and r.reasoning_tokens==20
    assert seen and set(seen)=={"isolated"}
    assert not list(d.glob("*.inflight"))

@pytest.mark.parametrize("changes",[
    {"reasoning_present":True,"reasoning_isolated":True,"reasoning_tokens":20},
    {"reasoning_tokens":1},
    {"reasoning_isolated":True},
    {"prompt_tokens":1999},
    {"completion_tokens":4097},
    {"finish_reason":"length"},
    {"content":"<think>hidden</think> answer"},
])
def test_strict_terminal_output_contract(setup,changes):
    with pytest.raises(AdmissionUnavailable):
        invoke(broker(setup,lambda *args:replace(reply(*args),**changes)))
    # A terminal but rejected answer does not leave the physical slot occupied.
    assert not list(setup[1].glob("*.inflight"))

@pytest.mark.parametrize("changes",[
    {"reasoning_present":True,"reasoning_isolated":False,"reasoning_tokens":20},
    {"reasoning_present":True,"reasoning_isolated":True,"reasoning_tokens":0},
    {"reasoning_present":True,"reasoning_isolated":True,"reasoning_tokens":50},
    {"reasoning_present":True,"reasoning_isolated":True,"reasoning_tokens":20,
     "content":"<analysis>hidden</analysis> answer"},
])
def test_isolated_profile_never_accepts_unattested_or_inline_reasoning(setup,changes):
    l,d,t=setup
    p=replace(P,reasoning_mode="isolated")
    b=HeavySlotBroker(l,d,p,t,lambda *_:True,lambda *args:replace(reply(*args),**changes),
                      resource_guard=lambda _target,_profile:True)
    with pytest.raises(AdmissionUnavailable):b(p,W,time.monotonic()+10)
    assert not list(d.glob("*.inflight"))

def test_workflow_uses_real_ledger_with_parallel_isolated_workers(setup):
    import hashlib

    from assistx.heavy_agent_context import Assignment, Evidence
    from assistx.heavy_agent_delivery import DeliveryStore, Review
    from assistx.heavy_agent_task_contract import Contract, EffectAudit, Observation, Requirement
    from assistx.heavy_agent_workflow import run_workflow
    l,d,t=setup
    p=replace(P,profile_id="isolated",reasoning_mode="isolated")
    c=Contract("Review two evidence records without deployment",(
        Requirement("a","read","repo","check-a","alpha"),
        Requirement("b","read","repo","check-b","beta")),("deploy",))
    assignments=tuple(Assignment(k,"verification",(k,),("source-"+k,),4096) for k in ("a","b"))
    evidence=tuple(Evidence("source-"+k,"source","receipt-"+k,(k,),v,
                     hashlib.sha256(v.encode()).hexdigest(),int(time.time()*1000))
                     for k,v in (("a","alpha"),("b","beta")))
    barrier=Barrier(2)
    slots=[]
    def upstream(target,call,slot,epoch,planned,deadline):
        slots.append(slot)
        barrier.wait(timeout=5)
        return replace(reply(target,call,slot,epoch,planned,deadline),
                       content={"a":"alpha","b":"beta"}[planned.work.task_id],
                       reasoning_present=True,reasoning_isolated=True,reasoning_tokens=20)
    def review(contract,r,a,answer,sha):
        return Review(contract.fingerprint,r.requirement_id,a.task_id,sha,
                      "review-"+a.task_id,answer==r.expected)
    def observe(contract,deadline):
        now=int(time.time()*1000)
        return [Observation(contract.fingerprint,r.requirement_id,r.target,r.check_id,
                   "observation-"+r.requirement_id,now,"pass",r.expected)
                   for r in contract.requirements],EffectAudit(contract.fingerprint,"audit",now,(),True)
    store=DeliveryStore(d)
    result=run_workflow(c,assignments,evidence,[p],lambda p,w:len(w.prompt.encode()),
        HeavySlotBroker(l,d,p,t,lambda target,profile:target==t and profile==p,upstream,
                        resource_guard=lambda _target,_profile:True),
        review,observe,store,parallel=2,vram_bytes=32*2**30,reserve_bytes=2*2**30)
    assert result["status"]=="verified" and sorted(slots)==[0,1]
    assert all(row["reasoning_tokens"]==20 for row in result["execution"]["workers"])
    for k,v in (("a","alpha"),("b","beta")):
        assert store.page(result["delivery"]["bundle_sha256"],c.fingerprint,k,
            principal="test-principal",grant="test-grant",binding="test-binding",
            read_if_authorized=lambda *a:a[-1]())["text"]==v
    assert not list(d.glob("*.inflight"))
    with sqlite3.connect(l.path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM resource_slot WHERE token_sha256 IS NOT NULL").fetchone()[0]==0

def test_pre_dispatch_failure_attaches_runtime_bound_receipt(setup):
    from assistx.heavy_agent_resource_guard import ResourceHold
    from assistx.heavy_agent_supervisor import BrokerPreDispatchReceipt
    l,d,t=setup;calls=[]
    def guard(*_):
        calls.append(True)
        if len(calls)==2:raise ResourceHold("runtime_swap_resident")
        return True
    b=HeavySlotBroker(l,d,P,t,lambda *_:True,
        lambda *_:pytest.fail("upstream must not be called"),resource_guard=guard)
    with pytest.raises(ResourceHold) as caught:invoke(b)
    receipt=caught.value.pre_dispatch_receipt
    assert isinstance(receipt,BrokerPreDispatchReceipt)
    assert receipt.request_sent is False
    assert receipt.task_id==W.work.task_id and receipt.profile_id==P.profile_id
    assert receipt.model_artifact_fingerprint==t.pin.artifact_fingerprint
    assert receipt.runtime_instance_id==t.pin.runtime_instance_id
    assert receipt.generation==t.generation
    assert receipt.receipt_id.startswith("broker-pre-dispatch-")
    assert not list(d.glob("*.inflight"))


def test_resource_guard_rechecks_before_dispatch_and_releases_unused_slot(setup):
    l,d,t=setup
    from assistx.heavy_agent_resource_guard import ResourceHold
    calls=[]
    def guard(*args):
        calls.append(args)
        if len(calls)==2:raise ResourceHold("runtime_swap_resident")
        return True
    b=HeavySlotBroker(l,d,P,t,lambda *_:True,lambda *_:pytest.fail("dispatch"),resource_guard=guard)
    with pytest.raises(ResourceHold):invoke(b)
    assert len(calls)==2 and not list(d.glob("*.inflight"))
    with sqlite3.connect(l.path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM resource_slot WHERE token_sha256 IS NOT NULL").fetchone()[0]==0

def test_resource_guard_revocation_during_inference_quarantines_slot(setup,monkeypatch):
    import assistx.heavy_agent_slot_broker as module
    monkeypatch.setattr(module,"_HEARTBEAT",0.02)
    l,d,t=setup;calls=[];entered=Event()
    def guard(*_):
        calls.append(True)
        return len(calls)<3  # deny at first heartbeat, after physical dispatch began
    def upstream(*args):
        entered.set();time.sleep(.12)
        return reply(*args)
    b=HeavySlotBroker(l,d,P,t,lambda *_:True,upstream,resource_guard=guard)
    with pytest.raises(AdmissionUnavailable):invoke(b)
    assert entered.is_set() and len(calls)>=3
    assert len(list(d.glob("*.inflight")))==1
    with sqlite3.connect(l.path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM resource_slot WHERE token_sha256 IS NOT NULL").fetchone()[0]==1


def test_shared_maintenance_drain_waits_for_inflight_and_blocks_both_brokers(setup):
    from threading import Event

    from assistx.heavy_agent_drain import Drain
    from assistx.lfm3_fenced_broker import FencedBroker
    l,d,t=setup
    entered,finish=Event(),Event()
    def up(*args):
        entered.set()
        assert finish.wait(5)
        return reply(*args)
    drain=Drain(l,d,lambda *_:True)
    legacy=FencedBroker(l,d,lambda *_:True,lambda *_:pytest.fail("legacy dispatch"))
    with ThreadPoolExecutor(max_workers=1) as pool:
        f=pool.submit(invoke,broker(setup,up))
        try:
            assert entered.wait(5)
            m=drain.begin()
            assert drain.status(m["drain_id"])["status"]=="draining_or_unresolved"
            assert not legacy.ready(t)
            with pytest.raises(AdmissionUnavailable,match="maintenance"):
                invoke(broker(setup,lambda *_:pytest.fail("heavy dispatch")))
        finally:finish.set()
        assert f.result(timeout=5).terminal
    assert drain.status(m["drain_id"])["status"]=="broker_drained"
    assert not legacy.ready(t)
    with pytest.raises(AdmissionUnavailable):
        drain.release_after_requalification(m["drain_id"],lambda *_:True)

def test_drain_never_treats_expired_orphan_as_drained(setup):
    from assistx.heavy_agent_drain import Drain
    l,d,t=setup
    with pytest.raises(TimeoutError):
        invoke(broker(setup,lambda *_:(_ for _ in ()).throw(TimeoutError())))
    drain=Drain(l,d,lambda *_:True);m=drain.begin()
    with sqlite3.connect(l.path) as c:
        c.execute("UPDATE resource_slot SET lease_expires_at_ms=1 WHERE token_sha256 IS NOT NULL")
    r=drain.status(m["drain_id"])
    assert r["inflight_markers"]==1 and r["occupied_slots"]==1 and r["status"]=="draining_or_unresolved"

def test_drain_release_requires_new_generation_and_owner_verification(setup):
    from assistx.heavy_agent_drain import Drain
    l,d,t=setup
    drain=Drain(l,d,lambda *_:True);m=drain.begin()
    with sqlite3.connect(l.path) as c:c.execute("UPDATE resource_grant SET generation=8")
    new=FencedSlotLedger(l.path,runtime_id="r1",generation=8,capacity=2,owner_receipt_sha256="a"*64)
    replacement=Drain(new,d,lambda *_:True)
    with pytest.raises(AdmissionUnavailable):
        replacement.release_after_requalification(m["drain_id"],lambda *_:False)
    assert list(d.glob("*.maintenance"))
    replacement.release_after_requalification(m["drain_id"],lambda *_:True)
    assert not list(d.glob("*.maintenance"))


def test_expired_lease_is_not_reclaimed_by_heavy_slot_broker(setup):
    ledger,d,t=setup
    p=P;authorize=lambda *_:True;upstream=reply
    now=int(time.time()*1000)
    ledger.acquire('stale-a','claim-a',duration_ms=1,now_ms=now,slot_index=0)
    ledger.acquire('stale-b','claim-b',duration_ms=1,now_ms=now,slot_index=1)
    time.sleep(.01)
    broker=HeavySlotBroker(ledger,d,p,t,authorize,
        lambda *_:pytest.fail('expired slots cannot dispatch'),
        resource_guard=lambda _target,_profile:True)
    with pytest.raises(AdmissionUnavailable):broker(p,W,time.monotonic()+10)
    assert ledger.free_slots()==()


def test_heavy_slot_broker_requires_explicit_resource_guard(setup):
    ledger,d,t=setup
    p=P;authorize=lambda *_:True;upstream=reply
    with pytest.raises(AdmissionUnavailable):
        HeavySlotBroker(ledger,d,p,t,authorize,upstream)
