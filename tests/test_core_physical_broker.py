import hashlib,json,sqlite3,time,os
from pathlib import Path
from dataclasses import asdict,replace
from types import SimpleNamespace
from uuid import uuid4
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from assistx import core_physical_broker as mod
from assistx.core_endpoint_harnesses import CORE_HARNESSES,resolve_projected_endpoint
from assistx.executor_security import ExecutorTokenCodec
from assistx.fleet_resource_slot_ledger import FencedSlotLedger,SlotLeaseDenied
from assistx.mobile_physical_execution import MobileTerminalObservation,MobileTerminalPersistenceReceipt,MobileExecutionHold
from assistx.model_specific_agent_loop import Binding
from assistx.model_specific_claim_runner import ClaimedModel
from test_core_endpoint_harnesses import projected

INK="local/inkling-2-mini"
QWEN="local/qwen4-35b-a3b"

@pytest.fixture
def rig(tmp_path,monkeypatch,request):
    aliases=getattr(request,"param",(INK,QWEN))
    group=CORE_HARNESSES[aliases[0]].resource_group
    runtime="runtime-"+group
    p=projected(*aliases)
    p.total_slots=1
    ledger_dir=tmp_path/"ledger";ledger_dir.mkdir(mode=0o700)
    path=ledger_dir/"slots.sqlite"
    markers=tmp_path/"markers";markers.mkdir(mode=0o700)
    now=int(time.time()*1000)
    with sqlite3.connect(path) as c:
        c.executescript("""
        CREATE TABLE resource_grant(id INTEGER PRIMARY KEY,runtime_id TEXT,generation INTEGER,capacity INTEGER,owner_receipt_sha256 TEXT,expires_at_ms INTEGER,status TEXT,clock_highwater_ms INTEGER);
        CREATE TABLE resource_slot(slot INTEGER PRIMARY KEY,fence_epoch INTEGER,token_sha256 TEXT,task_id TEXT,claim_id TEXT,lease_expires_at_ms INTEGER);
        """)
        c.execute("INSERT INTO resource_grant VALUES(1,?,?,?,?,?,?,?)",(runtime,3,1,"a"*64,now+120000,"active",now-1))
        c.execute("INSERT INTO resource_slot VALUES(0,0,NULL,NULL,NULL,0)")
    path.chmod(0o600)
    ledger=FencedSlotLedger(path,runtime_id=runtime,generation=3,capacity=1,owner_receipt_sha256="a"*64)
    signer=ExecutorTokenCodec(private_key=Ed25519PrivateKey.generate())
    verifier=ExecutorTokenCodec(public_key=signer.public_key)
    witness=Ed25519PrivateKey.generate()
    claims={"iss":"assistx","aud":["assistx-executor","auto-router"],"iat":now//1000,"nbf":now//1000,"exp":now//1000+60,
            "task_id":"task1","claim_id":"claim1","agent_id":"agent1","jti":"jti1","projection_generation":7,
            "owner_issuer":"fixture","owner_subject":"owner1","allowed_model_aliases":list(aliases),
            "scopes":["inference","complete"],"max_attempts":4,"max_input_tokens":8192,"max_output_tokens":1536}
    state={**claims,"active":True,"lease_expires_at_ts":now+120000}
    monkeypatch.setattr(mod,"read_claim_state",lambda *_:state)
    monkeypatch.setattr(mod,"current_supply_permits_effect",lambda *_:SimpleNamespace(allowed=True))
    events=[];used=set()
    terminal_dir=tmp_path/"terminals";terminal_dir.mkdir(mode=0o700)
    def consume(token,attempt,identity,binding):
        if attempt.attempt_id in used:return False
        used.add(attempt.attempt_id);events.append(("spend",attempt.alias));return True
    def upstream(endpoint,attempt,wire,eid,lease,deadline,cancel):
        events.append(("effect",endpoint.alias))
        assert json.loads(wire)["model"]==endpoint.policy.provider_model
        raw=json.dumps({"model":endpoint.policy.provider_model,"choices":[{"finish_reason":"stop","message":{"role":"assistant","content":'{"answer":"ok"}'}}]}).encode()
        term=MobileTerminalObservation(eid,lease.runtime_id,lease.generation,endpoint.artifact_fingerprint,
             lease.slot,lease.epoch,hashlib.sha256(lease.token.encode()).hexdigest(),
             hashlib.sha256(raw).hexdigest(),"stop",True)
        return term,raw
    def signable(r):
        d=asdict(r);d.pop("signature")
        return json.dumps(d,sort_keys=True,separators=(",",":")).encode()
    def persist(attempt,eid,target,identity,binding,terminal,response):
        events.append(("persist",attempt.alias))
        with (terminal_dir/(eid+".json")).open("xb") as f:
            f.write(response);f.flush();os.fsync(f.fileno())
        fd=os.open(terminal_dir,os.O_DIRECTORY)
        try: os.fsync(fd)
        finally: os.close(fd)
        target_sha=hashlib.sha256(json.dumps(asdict(target),sort_keys=True,separators=(",",":")).encode()).hexdigest()
        r=MobileTerminalPersistenceReceipt(uuid4().hex,eid,target_sha,binding.sha256,terminal.response_sha256,
                   int(time.time()*1000),1,"b"*64,"0"*128,True)
        return replace(r,signature=witness.sign(signable(r)).hex())
    def verify(attempt,r,terminal):
        witness.public_key().verify(bytes.fromhex(r.signature),signable(r))
        assert hashlib.sha256((terminal_dir/(r.execution_id+".json")).read_bytes()).hexdigest()==r.response_sha256
        events.append(("verify",attempt.alias));return True
    broker=mod.CorePhysicalBroker(resources={group:mod.GroupResource(ledger,markers)},
        verifier=verifier,neo_factory=lambda:SimpleNamespace(close=lambda:None),projection_loader=lambda:p,
        resource_guard=lambda *_:True,owner_check=lambda *_:True,consume_attempt=consume,upstream=upstream,
        persist_terminal=persist,verify_terminal=verify,cancel_upstream=lambda *_:None,count_tokens=lambda *_:100)
    def invoke(alias=INK,round=1,**changes):
        ep=resolve_projected_endpoint(p,alias)
        model=ClaimedModel(Binding(ep.model_instance_id,ep.policy.profile),alias,ep.policy.provider_model,8192,ep)
        payload={"model":model.provider_model,"messages":[{"role":"user","content":"review"}],
                 "max_tokens":512,"stream":False,"temperature":0.1}
        payload.update(changes)
        cid="agentloop:"+hashlib.sha256(json.dumps([claims["task_id"],claims["claim_id"],claims["agent_id"],7],separators=(",",":")).encode()).hexdigest()
        return broker(signer.encode(claims),model,payload,10,cid,round)
    return SimpleNamespace(broker=broker,invoke=invoke,events=events,used=used,ledger=ledger,path=path,
                          markers=markers,state=state,claims=claims,projection=p,upstream=upstream,signer=signer,verifier=verifier)

def occupied(r):
    with sqlite3.connect(r.path) as c:
        return c.execute("SELECT token_sha256 FROM resource_slot").fetchone()[0] is not None

def test_shared_slot_terminal_witness_before_release(rig):
    assert rig.invoke()["model"]==CORE_HARNESSES[INK].provider_model
    assert rig.events==[(s,INK) for s in ("spend","effect","persist","verify")]
    assert not occupied(rig) and not list(rig.markers.glob("*.inflight"))
    assert rig.invoke(QWEN,round=2)["model"]==CORE_HARNESSES[QWEN].provider_model
    assert not occupied(rig)

def test_replay_changed_wire_and_refreshed_jti_denied(rig):
    rig.invoke()
    rig.claims["jti"]="refresh"
    with pytest.raises(mod.CoreBrokerHold):
        rig.invoke(temperature=0.2)
    assert sum(e[0]=="effect" for e in rig.events)==1
    assert not occupied(rig)

def test_timeout_retains_shared_group_slot(rig):
    def fail(*_):
        raise TimeoutError("upstream outcome unknown")
    rig.broker.upstream=fail
    with pytest.raises(TimeoutError):
        rig.invoke()
    assert occupied(rig) and list(rig.markers.glob("*.inflight"))
    with pytest.raises(SlotLeaseDenied):
        rig.invoke(QWEN,round=2)
    assert len(rig.used)==1

def test_bad_witness_retains_occupancy(rig):
    rig.broker.verify_terminal=lambda *_:False
    with pytest.raises(MobileExecutionHold):
        rig.invoke()
    assert occupied(rig) and list(rig.markers.glob("*.inflight"))

def test_revoked_owner_denies_before_spend(rig):
    rig.state["owner_subject"]="different"
    with pytest.raises(mod.CoreBrokerHold):
        rig.invoke()
    assert not rig.events and not occupied(rig)

def test_wrong_native_terminal_retains_occupancy(rig):
    def wrong(*args):
        t,r=rig.upstream(*args)
        return replace(t,epoch=t.epoch+1),r
    rig.broker.upstream=wrong
    with pytest.raises(MobileExecutionHold):
        rig.invoke()
    assert occupied(rig) and list(rig.markers.glob("*.inflight"))

def test_budget_and_exact_model_reject_before_slot(rig):
    with pytest.raises(mod.CoreBrokerHold):
        rig.invoke(max_tokens=4096)
    with pytest.raises(mod.CoreBrokerHold):
        rig.invoke(model="wrong")
    assert not rig.events and not occupied(rig)

@pytest.mark.parametrize("rig",[(a,) for a in CORE_HARNESSES],indirect=True)
def test_each_core_endpoint_physical_receipt(rig):
    alias=rig.claims["allowed_model_aliases"][0]
    assert rig.invoke(alias,max_tokens=min(512,CORE_HARNESSES[alias].output_ceiling))["model"]==CORE_HARNESSES[alias].provider_model
    assert rig.events==[(s,alias) for s in ("spend","effect","persist","verify")]
    assert not occupied(rig)
