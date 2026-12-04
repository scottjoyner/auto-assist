import json
import sqlite3
import time
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import pytest
from assistx.fleet_resource_slot_ledger import FencedSlotLedger
from assistx.lfm3_admitted_runner import RuntimePin, AdmittedTarget, AdmissionUnavailable
from assistx.lfm3_fenced_broker import FencedBroker, TerminalResult
from assistx.lfm3_agent_canary import ToolUnavailable

@pytest.fixture
def setup(tmp_path):
    root=tmp_path/"sealed";root.mkdir(mode=0o700)
    db=root/"slots.db"
    now=int(time.time()*1000)
    with sqlite3.connect(db) as c:
        c.execute("CREATE TABLE resource_grant (id INTEGER PRIMARY KEY,runtime_id TEXT,generation INTEGER,capacity INTEGER,owner_receipt_sha256 TEXT,expires_at_ms INTEGER,status TEXT,clock_highwater_ms INTEGER)")
        c.execute("CREATE TABLE resource_slot (slot INTEGER PRIMARY KEY,fence_epoch INTEGER,token_sha256 TEXT,task_id TEXT,claim_id TEXT,lease_expires_at_ms INTEGER)")
        c.execute("INSERT INTO resource_grant VALUES (1,'r1',7,1,?,?,'active',?)",("a"*64,now+120000,now))
        c.execute("INSERT INTO resource_slot VALUES (0,0,NULL,NULL,NULL,0)")
    db.chmod(0o600)
    ledger=FencedSlotLedger(db,runtime_id="r1",generation=7,capacity=1,owner_receipt_sha256="a"*64)
    target=AdmittedTarget(RuntimePin("node","r1","m1","sha256:"+"b"*64),"model",7,now+60000)
    body={"model":"model","messages":[{"role":"user","content":"private prompt"}],"stream":False,"temperature":0,"max_tokens":256,
          "chat_template_kwargs":{"enable_thinking":False},"response_format":{"type":"json_schema"}}
    return ledger,root,target,body

def result(target):
    return TerminalResult(target,'{"answer":"ok"}',"stop",False,True)

def marker(root):
    return list(root.glob("*.inflight"))

def test_terminal_completion_releases_real_slot(setup):
    l,d,t,b=setup
    def upstream(target,body,timeout):
        with sqlite3.connect(l.path) as c:
            assert c.execute("SELECT token_sha256 FROM resource_slot").fetchone()[0]
        assert 0<timeout<=20
        assert "private prompt" not in marker(d)[0].read_text()
        return result(target)
    broker=FencedBroker(l,d,lambda _:True,upstream)
    assert broker.ready(t)
    assert len(broker(t,b).slot_receipt)==64
    assert not marker(d)
    with sqlite3.connect(l.path) as c:
        assert c.execute("SELECT token_sha256 FROM resource_slot").fetchone()[0] is None
    assert broker.ready(t)
    broker(t,b)

def test_timeout_persists_fence_across_broker_restart(setup):
    l,d,t,b=setup
    def fail(*_):raise TimeoutError()
    with pytest.raises(TimeoutError): FencedBroker(l,d,lambda _:True,fail)(t,b)
    assert len(marker(d))==1
    restarted=FencedBroker(l,d,lambda _:True,lambda *_:pytest.fail("must not dispatch"))
    assert not restarted.ready(t)
    with pytest.raises(AdmissionUnavailable):restarted(t,b)

@pytest.mark.parametrize("change",[{"terminal":False},{"target":None}])
def test_unattested_completion_blocks_reuse(setup,change):
    l,d,t,b=setup
    broker=FencedBroker(l,d,lambda _:True,lambda *_:replace(result(t),**change))
    with pytest.raises(ToolUnavailable):broker(t,b)
    assert not broker.ready(t)

def test_revocation_after_dispatch_preserves_fence(setup):
    l,d,t,b=setup
    approved=[True]
    def upstream(*_):
        approved[0]=False
        return result(t)
    broker=FencedBroker(l,d,lambda _:approved[0],upstream)
    with pytest.raises(AdmissionUnavailable):broker(t,b)
    assert marker(d)
    approved[0]=True
    assert not broker.ready(t)

def test_parallel_request_denied_before_dispatch(setup):
    l,d,t,b=setup
    entered,release=Event(),Event()
    def upstream(*_):
        entered.set()
        assert release.wait(5)
        return result(t)
    broker=FencedBroker(l,d,lambda _:True,upstream)
    with ThreadPoolExecutor(max_workers=1) as pool:
        f=pool.submit(broker,t,b)
        try:
            assert entered.wait(5)
            with pytest.raises(AdmissionUnavailable):broker(t,b)
        finally:release.set()
        assert f.result(timeout=5).finish_reason=="stop"

def test_unapproved_and_wrong_runtime_never_dispatch(setup):
    l,d,t,b=setup
    for broker,target in [(FencedBroker(l,d,lambda _:False,lambda *_:pytest.fail("dispatch")),t),
                          (FencedBroker(l,d,lambda _:True,lambda *_:pytest.fail("dispatch")),replace(t,generation=8))]:
        with pytest.raises(AdmissionUnavailable):broker(target,b)
    assert not marker(d)

def test_unsafe_payload_never_dispatches(setup):
    l,d,t,b=setup
    broker=FencedBroker(l,d,lambda _:True,lambda *_:pytest.fail("dispatch"))
    with pytest.raises(ToolUnavailable):broker(t,{**b,"stream":True})
    assert not marker(d)

def test_two_runtime_standard_runner_integration(setup):
    from assistx.lfm3_admitted_runner import AdmittedRunner
    from assistx.lfm3_fenced_broker import FencedBrokerSet
    from assistx.mobile_standard_agent import StandardAgentResponse
    l,d,t,b=setup
    db=d/"worker.db"
    with sqlite3.connect(l.path) as src, sqlite3.connect(db) as dst:
        src.backup(dst)
        dst.execute("UPDATE resource_grant SET runtime_id='r2'")
    db.chmod(0o600)
    worker_ledger=FencedSlotLedger(db,runtime_id="r2",generation=7,capacity=1,owner_receipt_sha256="a"*64)
    worker_pin=RuntimePin("worker","r2","m2","sha256:"+"c"*64)
    now=int(time.time()*1000)
    projection={"schema_version":"2","source":"assistx","generated_at_ms":now-100,"expires_at_ms":now+60000,
        "generation":7,"providers":[{"enabled":True,"node_id":p.node_id,"runtime_instance_id":p.runtime_instance_id,
        "quota_class":"local","parallel_slots":1,"models":[{"model_instance_id":p.model_instance_id,
        "artifact_fingerprint":p.artifact_fingerprint,"provider_model":p.model_instance_id,
        "capabilities":["chat","local_only","structured_output","thinking_control"]}]} for p in (t.pin,worker_pin)]}
    policy={p.node_id:{"allow_agent_runtime":True,"worker_mode":"inference"} for p in (t.pin,worker_pin)}
    calls=[]
    def upstream(target,body,timeout):
        calls.append(target.pin.runtime_instance_id)
        key=body["response_format"]["json_schema"]["schema"]["required"][0]
        output={"action":"delegate"} if key=="action" else {"integer_result":5050} if key=="integer_result" else {"answer":"5050"}
        return TerminalResult(target,json.dumps(output),"stop",False,True)
    brokers=FencedBrokerSet({"r1":FencedBroker(l,d,lambda _:True,upstream),
                             "r2":FencedBroker(worker_ledger,d,lambda _:True,upstream)})
    runner=AdmittedRunner(controller=t.pin,worker=worker_pin,projection=lambda:projection,
        policy=lambda:policy,broker=brokers,broker_ready=brokers.ready,evidence_tools={})
    assert runner.ready()
    r=runner("Delegate this calculation to the other worker: sum integers 1 to 100.")
    StandardAgentResponse.model_validate(r)
    assert r["status"]=="completed" and r["verification"]["status"]=="verified"
    assert calls==["r2"]
    assert not marker(d)
    for ledger in (l,worker_ledger):
        with sqlite3.connect(ledger.path) as c:
            assert c.execute("SELECT token_sha256 FROM resource_slot").fetchone()[0] is None
    # A persistent fence must make the entire paired agent unavailable.
    (d/brokers._brokers["r2"].name).write_text("unresolved")
    assert not runner.ready()
    with pytest.raises(AdmissionUnavailable):runner("Hello!")
    assert calls==["r2"]

def test_legacy_checks_heavy_marker_even_without_maintenance(setup):
    l,d,t,b=setup
    broker=FencedBroker(l,d,lambda _:True,lambda *_:pytest.fail("dispatch"))
    (d/(broker.prefix+".slot-0.inflight")).write_text("unresolved")
    assert not broker.ready(t)
    with pytest.raises(AdmissionUnavailable):broker(t,b)

def test_legacy_drain_blocks_dispatch_and_survives_reopen(setup):
    from assistx.heavy_agent_drain import Drain
    l,d,t,b=setup
    m=Drain(l,d,lambda *_:True).begin()
    broker=FencedBroker(l,d,lambda _:True,lambda *_:pytest.fail("dispatch"))
    assert not broker.ready(t)
    with pytest.raises(AdmissionUnavailable,match="maintenance"):broker(t,b)
    r=Drain(l,d,lambda *_:True).status(m["drain_id"])
    assert r["status"]=="broker_drained" and not r["all_client_dispatch_drain_verified"]

def test_active_legacy_call_finishes_after_drain_begins(setup):
    from assistx.heavy_agent_drain import Drain
    l,d,t,b=setup
    entered,finish=Event(),Event()
    def upstream(*_):
        entered.set()
        assert finish.wait(5)
        return result(t)
    broker=FencedBroker(l,d,lambda _:True,upstream)
    drain=Drain(l,d,lambda *_:True)
    with ThreadPoolExecutor(max_workers=1) as pool:
        f=pool.submit(broker,t,b)
        try:
            assert entered.wait(5)
            m=drain.begin()
            assert drain.status(m["drain_id"])["status"]=="draining_or_unresolved"
            assert not broker.ready(t)
        finally:finish.set()
        assert f.result(timeout=5).finish_reason=="stop"
    assert drain.status(m["drain_id"])["status"]=="broker_drained"

def test_pre_dispatch_release_failure_keeps_legacy_marker(setup,monkeypatch):
    l,d,t,b=setup
    def fail(*_):raise RuntimeError("release unavailable")
    monkeypatch.setattr(l,"validate_effect",fail)
    monkeypatch.setattr(l,"release",fail)
    broker=FencedBroker(l,d,lambda _:True,lambda *_:pytest.fail("dispatch"))
    with pytest.raises(RuntimeError):broker(t,b)
    assert marker(d) and not broker.ready(t)


def test_expired_slot_lease_is_not_reclaimed_by_legacy_broker(setup):
    l,d,t,b=setup
    now=int(time.time()*1000)
    l.acquire("expired-task","expired-claim",duration_ms=1,now_ms=now)
    time.sleep(.01)
    broker=FencedBroker(l,d,lambda _:True,lambda *_:pytest.fail("expired slot must not dispatch"))
    assert not broker.ready(t)
    with pytest.raises(AdmissionUnavailable):broker(t,b)
    assert not marker(d)
    with sqlite3.connect(l.path) as conn:
        row=conn.execute("SELECT token_sha256,task_id FROM resource_slot WHERE slot=0").fetchone()
    assert row[0] is not None and row[1]=="expired-task"
