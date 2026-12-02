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

def make(setup,up):
    l,d,t,b=setup;return HeavyFencedBroker(l,d,lambda _:True,up,context_tokens=65536,tokenize=lambda _:40000,allow_thinking=True,renew_seconds=.05)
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
    broker=HeavyFencedBroker(l,d,lambda _:True,lambda *_:pytest.fail('dispatch'),context_tokens=4096,tokenize=lambda _:4000)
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
