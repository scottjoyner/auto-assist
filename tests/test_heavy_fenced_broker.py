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

def make(setup,up,memory_ready=lambda:True,slot_ready=lambda *_:True):
    l,d,t,b=setup;return HeavyFencedBroker(l,d,lambda _:True,up,context_tokens=65536,tokenize=lambda _:40000,memory_ready=memory_ready,slot_ready=slot_ready,allow_thinking=True,renew_seconds=.05)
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
    broker=HeavyFencedBroker(l,d,lambda _:True,lambda *_:pytest.fail('dispatch'),context_tokens=4096,tokenize=lambda _:4000,memory_ready=lambda:True,slot_ready=lambda *_:True)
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


def test_memory_denial_before_dispatch_leaves_no_lease_or_marker(setup):
    l,d,t,b=setup
    checks=iter([True,False])
    broker=make(setup,lambda *_:pytest.fail('unsafe dispatch'),lambda:next(checks))
    with pytest.raises(AdmissionUnavailable):broker(t,b)
    assert not list(d.glob('*.inflight'))
    with sqlite3.connect(l.path) as c:assert c.execute('SELECT count(*) FROM resource_slot WHERE token_sha256 IS NOT NULL').fetchone()[0]==0

def test_memory_gate_is_mandatory_and_ready_fails_closed(setup):
    l,d,t,b=setup
    with pytest.raises(TypeError):HeavyFencedBroker(l,d,lambda _:True,lambda *_:None,context_tokens=65536,tokenize=lambda _:1)
    def bad():raise RuntimeError('private')
    broker=make(setup,lambda *_:pytest.fail('unsafe dispatch'),bad)
    assert broker.ready(t) is False
    with pytest.raises(AdmissionUnavailable):broker(t,b)
    assert not list(d.glob('*.inflight'))

def test_memory_pressure_after_dispatch_quarantines_slot(setup):
    l,d,t,b=setup;healthy=True
    def upstream(target,body,timeout,slot):
        nonlocal healthy
        healthy=False
        return TerminalResult(target,'{}','stop',False,True,slot)
    broker=make(setup,upstream,lambda:healthy)
    with pytest.raises(AdmissionUnavailable):broker(t,b)
    assert len(list(d.glob('*.inflight')))==1
    assert broker.ready(t) is False


def test_capacity_snapshot_excludes_quarantine_and_unresolved_ledger(setup):
    l,d,t,b=setup
    broker=make(setup,lambda *_:None)
    assert broker.available_slots(t)==(0,1)
    (d/(broker.name+'.slot-0.inflight')).touch()
    assert broker.available_slots(t)==(1,)
    l.acquire('other-task','other-claim',slot_index=1)
    assert not broker.ready(t)
    assert broker.available_slots(t)==()


def test_capacity_snapshot_requires_active_grant(setup):
    l,d,t,b=setup
    with sqlite3.connect(l.path) as c:c.execute("UPDATE resource_grant SET status='revoked'")
    broker=make(setup,lambda *_:None)
    assert not broker.ready(t)


def test_physical_busy_slot_skipped_even_when_ledger_free(setup):
    l,d,t,b=setup;seen=[]
    def upstream(target,body,timeout,slot):
        seen.append(slot);return TerminalResult(target,'{}','stop',False,True,slot)
    broker=make(setup,upstream,slot_ready=lambda target,slot:slot==1)
    assert broker.available_slots(t)==(1,)
    broker(t,b);assert seen==[1]
    assert not list(d.glob('*.inflight'))


def test_physical_slot_becomes_busy_before_dispatch_releases_cleanly(setup):
    l,d,t,b=setup;checks=iter([True,False])
    broker=make(setup,lambda *_:pytest.fail('unsafe dispatch'),slot_ready=lambda *_:next(checks))
    with pytest.raises(AdmissionUnavailable):broker(t,b)
    assert not list(d.glob('*.inflight'))
    assert l.free_slots()==(0,1)


def test_tokenizer_time_counts_against_dispatch_deadline(setup):
    l,d,t,b=setup;broker=make(setup,lambda *_:pytest.fail('deadline already exhausted'))
    def tokenize(_):time.sleep(.03);return 100
    broker.tokenize=tokenize
    with pytest.raises(AdmissionUnavailable):broker(t,b,seconds=.01)
    assert not list(d.glob('*.inflight'))
    assert l.free_slots()==(0,1)
