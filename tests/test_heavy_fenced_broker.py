import sqlite3,time,threading
from concurrent.futures import ThreadPoolExecutor
import pytest
from assistx.fleet_resource_slot_ledger import FencedSlotLedger
from assistx.lfm3_admitted_runner import RuntimePin,AdmittedTarget,AdmissionUnavailable
from assistx.lfm3_fenced_broker import TerminalResult
from assistx.heavy_fenced_broker import HeavyFencedBroker
@pytest.fixture
def setup(tmp_path):
    root=tmp_path/'sealed';root.mkdir(mode=0o700);db=root/'slots.db';now=int(time.time()*1000)
    with sqlite3.connect(db) as c:
        c.execute('CREATE TABLE resource_grant (id INTEGER PRIMARY KEY,runtime_id TEXT,generation INTEGER,capacity INTEGER,owner_receipt_sha256 TEXT,expires_at_ms INTEGER,status TEXT,clock_highwater_ms INTEGER)')
        c.execute('CREATE TABLE resource_slot (slot INTEGER PRIMARY KEY,fence_epoch INTEGER,token_sha256 TEXT,task_id TEXT,claim_id TEXT,lease_expires_at_ms INTEGER)')
        c.execute("INSERT INTO resource_grant VALUES (1,'r1',7,2,?,?,'active',?)",('a'*64,now+120000,now))
        c.executemany('INSERT INTO resource_slot VALUES (?,0,NULL,NULL,NULL,0)',[(0,),(1,)])
    db.chmod(0o600)
    l=FencedSlotLedger(db,runtime_id='r1',generation=7,capacity=2,owner_receipt_sha256='a'*64)
    t=AdmittedTarget(RuntimePin('x1','r1','m1','sha256:'+'b'*64),'ornith',7,now+60000)
    b={'model':'ornith','messages':[],'stream':False,'temperature':0,'max_tokens':4096,'chat_template_kwargs':{'enable_thinking':True},'response_format':{}}
    return l,root,t,b

def make(setup,up,*,memory_ready=lambda:True,slot_ready=lambda _target,_slot:True):
    l,d,t,b=setup
    return HeavyFencedBroker(l,d,lambda _:True,up,context_tokens=65536,
        tokenize=lambda _:40000,memory_ready=memory_ready,slot_ready=slot_ready,
        allow_thinking=True,renew_seconds=.05)
def test_two_slots_overlap_and_renew(setup):
    l,d,t,b=setup;barrier=threading.Barrier(2,timeout=3);seen=[]
    def upstream(target,body,timeout,slot):
        seen.append(slot);barrier.wait();time.sleep(.15);return TerminalResult(target,'{}','stop',True,True,slot)
    broker=make(setup,upstream)
    with ThreadPoolExecutor(2) as p:rs=list(p.map(lambda _:broker(t,b),range(2)))
    assert sorted(seen)==[0,1] and len({r.slot_receipt for r in rs})==2
    assert not list(d.glob('*.inflight'))
    with sqlite3.connect(l.path) as c:assert c.execute('SELECT count(*) FROM resource_slot WHERE token_sha256 IS NOT NULL').fetchone()[0]==0

def test_ambiguous_slot_quarantined_other_slot_usable(setup):
    l,d,t,b=setup;seen=[]
    def fail(target,body,timeout,slot):seen.append(slot);raise TimeoutError()
    with pytest.raises(TimeoutError):make(setup,fail)(t,b)
    assert len(list(d.glob('*.inflight')))==1
    def ok(target,body,timeout,slot):seen.append(slot);return TerminalResult(target,'{}','stop',False,True,slot)
    make(setup,ok)(t,b);assert seen==[0,1]
    assert len(list(d.glob('*.inflight')))==1

def test_context_and_thinking_guard(setup):
    l,d,t,b=setup
    broker=HeavyFencedBroker(l,d,lambda _:True,lambda *_:pytest.fail('dispatch'),
        context_tokens=4096,tokenize=lambda _:4000,memory_ready=lambda:True,
        slot_ready=lambda _target,_slot:True)
    with pytest.raises(Exception):broker(t,b)
    with pytest.raises(Exception):broker(t,{**b,'chat_template_kwargs':{'enable_thinking':False}})
    assert not list(d.glob('*.inflight'))


def test_wrong_physical_slot_never_releases(setup):
    l,d,t,b=setup
    with pytest.raises(Exception):
        make(setup,lambda target,body,timeout,slot:TerminalResult(target,'{}','stop',False,True,1-slot))(t,b)
    assert len(list(d.glob('*.inflight')))==1

def test_legacy_cannot_reuse_unresolved_heavy_runtime(setup):
    from assistx.lfm3_fenced_broker import FencedBroker
    l,d,t,b=setup
    def fail(*_):raise TimeoutError()
    with pytest.raises(TimeoutError):make(setup,fail)(t,b)
    legacy=FencedBroker(l,d,lambda _:True,lambda *_:pytest.fail('unsafe dispatch'))
    with pytest.raises(AdmissionUnavailable):legacy(t,{**b,'max_tokens':256,'chat_template_kwargs':{'enable_thinking':False}})


def test_ready_reports_remaining_physical_slot_capacity(setup):
    l,d,t,b=setup
    entered={0:threading.Event(),1:threading.Event()}
    release=threading.Event()
    def upstream(target,body,timeout,slot):
        entered[slot].set()
        assert release.wait(5)
        return TerminalResult(target,'{}','stop',False,True,slot)
    broker=make(setup,upstream)
    assert broker.ready(t)
    with ThreadPoolExecutor(2) as pool:
        first=pool.submit(broker,t,b)
        try:
            assert entered[0].wait(5)
            assert broker.ready(t)  # second physical slot remains available
            second=pool.submit(broker,t,b)
            assert entered[1].wait(5)
            assert not broker.ready(t)  # both physical slots are occupied
        finally:
            release.set()
        first.result(timeout=5);second.result(timeout=5)
    assert broker.ready(t)


def test_maintenance_drain_blocks_new_heavy_dispatch(setup):
    from assistx.heavy_agent_drain import Drain
    l,d,t,b=setup
    broker=make(setup,lambda *_:pytest.fail('dispatch during maintenance'))
    marker=Drain(l,d,lambda *_:True).begin()
    assert not broker.ready(t)
    with pytest.raises(AdmissionUnavailable,match='maintenance'):
        broker(t,b)
    assert not list(d.glob('*.slot-*.inflight'))
    assert Drain(l,d,lambda *_:True).status(marker['drain_id'])['status']=='broker_drained'


def test_active_heavy_slot_finishes_and_drain_waits_for_it(setup):
    from assistx.heavy_agent_drain import Drain
    l,d,t,b=setup
    entered=threading.Event();release=threading.Event()
    def upstream(target,body,timeout,slot):
        entered.set()
        assert release.wait(5)
        return TerminalResult(target,'{}','stop',False,True,slot)
    broker=make(setup,upstream);drain=Drain(l,d,lambda *_:True)
    with ThreadPoolExecutor(1) as pool:
        future=pool.submit(broker,t,b)
        try:
            assert entered.wait(5)
            marker=drain.begin()
            assert drain.status(marker['drain_id'])['status']=='draining_or_unresolved'
            assert not broker.ready(t)
            with pytest.raises(AdmissionUnavailable,match='maintenance'):
                broker(t,b)
        finally:
            release.set()
        future.result(timeout=5)
    assert drain.status(marker['drain_id'])['status']=='broker_drained'


def test_active_legacy_mode_excludes_heavy_broker(setup):
    from assistx.lfm3_fenced_broker import FencedBroker
    l,d,t,b=setup;entered=threading.Event();release=threading.Event()
    legacy_body={**b,'max_tokens':256,'chat_template_kwargs':{'enable_thinking':False}}
    def upstream(*_):
        entered.set()
        assert release.wait(5)
        return TerminalResult(t,'{}','stop',False,True)
    legacy=FencedBroker(l,d,lambda _:True,upstream)
    heavy=make(setup,lambda *_:pytest.fail('cross-mode dispatch'))
    with ThreadPoolExecutor(1) as pool:
        future=pool.submit(legacy,t,legacy_body)
        try:
            assert entered.wait(5)
            assert not heavy.ready(t)
            with pytest.raises(AdmissionUnavailable,match='incompatible runtime broker active'):
                heavy(t,b)
        finally:
            release.set()
        future.result(timeout=5)
    assert heavy.ready(t)


def test_memory_admission_is_required_before_dispatch(setup):
    l,d,t,b=setup
    broker=make(setup,lambda *_:pytest.fail('memory hold must prevent dispatch'),memory_ready=lambda:False)
    assert not broker.ready(t)
    with pytest.raises(AdmissionUnavailable,match='memory admission'):
        broker(t,b)
    assert not list(d.glob('*.slot-*.inflight'))
    assert l.free_slots()==(0,1)


def test_physical_slot_admission_is_required_before_dispatch(setup):
    l,d,t,b=setup
    broker=make(setup,lambda *_:pytest.fail('slot hold must prevent dispatch'),slot_ready=lambda _t,_s:False)
    assert broker.available_slots(t)==()
    with pytest.raises(AdmissionUnavailable,match='worker slot'):
        broker(t,b)
    assert not list(d.glob('*.slot-*.inflight'))
    assert l.free_slots()==(0,1)


def test_memory_gate_revocation_before_dispatch_releases_reserved_slot(setup):
    l,d,t,b=setup;calls=[]
    def memory():
        calls.append(True)
        return len(calls)<2  # initial pass; post-lease check fails before dispatch
    broker=make(setup,lambda *_:pytest.fail('must not dispatch'),memory_ready=memory)
    with pytest.raises(AdmissionUnavailable,match='memory admission'):
        broker(t,b)
    assert len(calls)==2
    assert not list(d.glob('*.slot-*.inflight'))
    assert l.free_slots()==(0,1)


def test_memory_gate_failure_after_dispatch_quarantines_slot(setup):
    l,d,t,b=setup;calls=[];entered=threading.Event()
    def memory():
        calls.append(True)
        return len(calls)<3  # heartbeat revokes after dispatch has begun
    def upstream(target,body,timeout,slot):
        entered.set();time.sleep(.12)
        return TerminalResult(target,'{}','stop',False,True,slot)
    broker=make(setup,upstream,memory_ready=memory)
    with pytest.raises(Exception):broker(t,b)
    assert entered.is_set() and len(calls)>=3
    assert len(list(d.glob('*.slot-*.inflight')))==1
    assert len(l.free_slots())==1


def test_expired_lease_is_not_counted_or_reclaimed_as_free_capacity(setup):
    l,d,t,b=setup;now=int(time.time()*1000)
    expired=l.acquire('stale-task','stale-claim',duration_ms=1,now_ms=now,slot_index=0)
    l.acquire('active-task','active-claim',duration_ms=10000,now_ms=now+2,slot_index=1)
    time.sleep(.01)
    assert l.free_slots()==()
    broker=make(setup,lambda *_:pytest.fail('expired lease must not be reclaimed'))
    assert not broker.ready(t)
    with pytest.raises(AdmissionUnavailable,match='worker slot'):
        broker(t,b)
    with sqlite3.connect(l.path) as conn:
        row=conn.execute('SELECT fence_epoch,token_sha256,task_id FROM resource_slot WHERE slot=0').fetchone()
    assert row[0]==expired.epoch and row[1] is not None and row[2]=='stale-task'
