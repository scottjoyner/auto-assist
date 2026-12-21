import sqlite3
from dataclasses import replace
from types import SimpleNamespace
import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from assistx.core_endpoint_harnesses import CORE_HARNESSES
from assistx.core_witnessed_attempt import CoreWitnessedAttemptConsumer
from assistx.core_witnessed_terminal import CoreWitnessedTerminalStore,CORE_TERMINAL_SCHEMA
from assistx.inference_attempt_ledger import SCHEMA,ClaimGrant,DurableAttemptLedger,AttemptDenied
from assistx.inference_attempt_recovery import RecoverableWitnessedAttemptLedger
from assistx.inference_attempt_witness import state_root
from assistx.mobile_physical_execution import MobileExecutionHold
from test_core_physical_broker import rig,occupied,INK  # noqa: F401
from test_inference_attempt_witness import SyntheticWitness

@pytest.fixture
def terminal_store(rig,tmp_path):
    root=tmp_path/"terminal-authority";root.mkdir(mode=0o700)
    path=root/"attempts.sqlite";capsules=root/"capsules";capsules.mkdir(mode=0o700)
    with sqlite3.connect(path) as c:
        c.executescript(SCHEMA+CORE_TERMINAL_SCHEMA)
        c.execute("INSERT INTO authority VALUES(1,'terminal-test',0)")
    path.chmod(0o600)
    base=DurableAttemptLedger(path,"terminal-test",rig.verifier)
    c=rig.claims
    base.provision(ClaimGrant(c["task_id"],c["claim_id"],c["agent_id"],c["owner_issuer"],c["owner_subject"],
                              c["projection_generation"],c["exp"]*1000,4))
    with sqlite3.connect(path) as db:witness=SyntheticWitness(state_root(db))
    authority=RecoverableWitnessedAttemptLedger(path,"terminal-test",rig.verifier,
                witness=witness,witness_key=witness.key.public_key(),capsule_directory=capsules)
    key=AESGCM.generate_key(bit_length=256)
    store=CoreWitnessedTerminalStore(authority,key)
    rig.broker.consume_attempt=CoreWitnessedAttemptConsumer(authority)
    records=[]
    def persist(*args):
        receipt=store.persist(*args)
        records.append((args[0],receipt,args[-2],args[-1]))
        return receipt
    rig.broker.persist_terminal=persist
    rig.broker.verify_terminal=store.verify
    return SimpleNamespace(store=store,authority=authority,witness=witness,records=records,key=key)

@pytest.mark.parametrize("rig",[(a,) for a in CORE_HARNESSES],indirect=True)
def test_all_core_endpoints_encrypt_and_witness_before_release(rig,terminal_store):
    a=rig.claims["allowed_model_aliases"][0]
    rig.invoke(a,max_tokens=min(512,CORE_HARNESSES[a].output_ceiling))
    t=terminal_store
    assert t.witness.generation==3 and not occupied(rig)
    attempt,receipt,terminal,raw=t.records[0]
    assert t.store.verify(attempt,receipt,terminal)
    with sqlite3.connect(t.authority.path) as c:
        assert state_root(c)==t.witness.root
        rows=c.execute("SELECT nonce_hex,ciphertext_hex FROM core_terminals").fetchall()
    assert len(rows)==1 and len(bytes.fromhex(rows[0][0]))==12
    assert raw not in t.authority.path.read_bytes()
    assert all(raw not in p.read_bytes() for p in t.authority._capsules.glob("*.sqlite"))

def test_receipt_tamper_and_wrong_key_rejected(rig,terminal_store):
    rig.invoke();t=terminal_store;a,r,n,_=t.records[0]
    for bad in (replace(r,durable=False),replace(r,persisted_at_ms=0),replace(r,signature="00"*64),replace(r,slot_binding_sha256="0"*64),
                replace(r,persisted_at_ms=r.persisted_at_ms+1),
                replace(r,witness_root_sha256="a"*64)):
        assert not t.store.verify(a,bad,n)
    assert not CoreWitnessedTerminalStore(t.authority,AESGCM.generate_key(bit_length=256)).verify(a,r,n)
    assert not t.store.verify(replace(a,output_tokens=a.output_tokens-1),r,n)

def test_tampered_ciphertext_and_rollback_refused(rig,terminal_store):
    t=terminal_store;old=t.authority.path.read_bytes()
    rig.invoke();a,r,n,_=t.records[0]
    with sqlite3.connect(t.authority.path) as c:
        c.execute("UPDATE core_terminals SET ciphertext_hex='00'")
    assert not t.store.verify(a,r,n)
    t.authority.path.write_bytes(old)
    assert not t.store.verify(a,r,n)

def test_lost_terminal_ack_holds_slot_and_recovers_ciphertext(rig,terminal_store):
    t=terminal_store;advance=t.witness.advance
    def lose_terminal(*args):
        if t.witness.generation==2:t.witness.mode="lost"
        return advance(*args)
    t.witness.advance=lose_terminal
    with pytest.raises(MobileExecutionHold):rig.invoke()
    assert occupied(rig) and t.witness.generation==3
    t.witness.mode=None
    dst=t.authority.path.parent/"recovered.sqlite"
    assert t.authority.export_candidate(dst)[0]==3
    with sqlite3.connect(dst) as c:
        assert c.execute("SELECT count(*) FROM core_terminals").fetchone()==(1,)
        assert state_root(c)==t.witness.root
    assert not t.records

def test_no_consumed_attempt_no_terminal_commit(rig,terminal_store):
    t=terminal_store
    rig.broker.consume_attempt=lambda *_:True
    with pytest.raises(MobileExecutionHold):rig.invoke()
    assert occupied(rig) and t.witness.generation==0
    with sqlite3.connect(t.authority.path) as c:
        assert c.execute("SELECT count(*) FROM core_terminals").fetchone()==(0,)

def test_constructor_rejects_tampered_or_unprovisioned_schema(terminal_store):
    t=terminal_store
    with sqlite3.connect(t.authority.path) as c:
        c.execute("DROP TABLE core_terminals")
    with pytest.raises(AttemptDenied,match="terminal_witness_state_mismatch"):
        CoreWitnessedTerminalStore(t.authority,t.key)

@pytest.mark.parametrize("binding,stamp",[("wrong",100),("expected",101),("expected",0)])
def test_spend_binding_and_persistence_time_boundary(rig,terminal_store,binding,stamp):
    from assistx.inference_attempt_ledger import AttemptDenied
    import sqlite3
    with sqlite3.connect(":memory:") as c:
        c.execute("CREATE TABLE dispatch_fences(request_key TEXT,binding_digest TEXT,consumed_at_ms INTEGER)")
        c.execute("INSERT INTO dispatch_fences VALUES(?,?,?)",("request",binding,stamp))
        metadata={"request_key":"request","dispatch_sha256":"expected","persisted_at_ms":100}
        with pytest.raises(AttemptDenied,match="terminal_without_consumed_physical_attempt"):
            terminal_store.store._require_spend(c,metadata)


def test_recover_response_exact_binding_without_new_effect(rig,terminal_store):
    t=terminal_store
    rig.invoke();a,r,n,raw=t.records[0]
    before=t.authority.path.read_bytes();generation=t.witness.generation;events=list(rig.events)
    assert t.store.recover_response(a,n)==raw
    assert t.store.recover_response(a,n)==raw
    for aa,nn in ((replace(a,claim_id="other"),n),(replace(a,output_tokens=a.output_tokens-1),n),
                  (a,replace(n,execution_id="f"*32)),(a,replace(n,response_sha256="0"*64))):
        with pytest.raises(AttemptDenied):t.store.recover_response(aa,nn)
    with pytest.raises(AttemptDenied):
        CoreWitnessedTerminalStore(t.authority,AESGCM.generate_key(bit_length=256)).recover_response(a,n)
    assert t.authority.path.read_bytes()==before and t.witness.generation==generation
    assert rig.events==events and not occupied(rig)


def test_recover_response_from_witnessed_capsule_without_ack(rig,terminal_store):
    t=terminal_store;advance=t.witness.advance;captured=[]
    def capture(*args):
        terminal,raw=rig.upstream(*args);captured.append((args[1],terminal,raw));return terminal,raw
    def lose_terminal(*args):
        if t.witness.generation==2:t.witness.mode="lost"
        return advance(*args)
    rig.broker.upstream=capture;t.witness.advance=lose_terminal
    with pytest.raises(MobileExecutionHold):rig.invoke()
    assert occupied(rig) and t.witness.generation==3 and not t.records
    a,n,raw=captured[0];t.witness.mode=None
    before=t.authority.path.read_bytes();events=list(rig.events)
    with pytest.raises(AttemptDenied):t.store.recover_response(a,n)
    dst=t.authority.path.parent/"terminal-readback.sqlite"
    generation,root=t.authority.export_candidate(dst)
    reopened=RecoverableWitnessedAttemptLedger(dst,t.authority.authority_id,t.authority.verifier,
        witness=t.witness,witness_key=t.witness.key.public_key(),capsule_directory=t.authority._capsules)
    candidate_before=dst.read_bytes()
    assert CoreWitnessedTerminalStore(reopened,t.key).recover_response(a,n)==raw
    assert dst.read_bytes()==candidate_before and t.authority.path.read_bytes()==before
    assert (t.witness.generation,t.witness.root)==(generation,root)
    assert occupied(rig) and rig.events==events and len(captured)==1


def test_recover_response_rejects_tampered_state(rig,terminal_store):
    t=terminal_store;rig.invoke();a,_,n,_=t.records[0]
    with sqlite3.connect(t.authority.path) as c:c.execute("UPDATE core_terminals SET ciphertext_hex='00'")
    with pytest.raises(AttemptDenied):t.store.recover_response(a,n)


def test_recover_answer_candidate_exact_claim_and_projection(rig,terminal_store):
    import hashlib
    t=terminal_store;rig.invoke();a,_,n,raw=t.records[0]
    args=dict(projection=rig.projection,task_id=a.task_id,claim_id=a.claim_id,agent_id=a.agent_id)
    with pytest.raises(AttemptDenied):t.store.recover_answer_candidate(a,n,**args)
    rig.projection.revision="fixture-revision"
    before=t.authority.path.read_bytes();generation=t.witness.generation;events=list(rig.events)
    result=t.store.recover_answer_candidate(a,n,**args)
    assert result['status']=='RECOVERED_ANSWER_CANDIDATE' and result['answer']=='ok'
    assert result['answer_sha256']==hashlib.sha256(b'ok').hexdigest()
    assert result['response_sha256']==hashlib.sha256(raw).hexdigest()
    assert result['publication_authorized'] is False and result['slot_release_authorized'] is False
    assert t.store.recover_answer_candidate(a,n,**args)==result
    for field in ('task_id','claim_id','agent_id'):
        with pytest.raises(AttemptDenied):t.store.recover_answer_candidate(a,n,**{**args,field:'other'})
    for bad in (replace(a,round=2),replace(a,projection_generation=99),replace(a,correlation_id='agentloop:'+'f'*64),replace(a,runtime_id='other')):
        with pytest.raises(AttemptDenied):t.store.recover_answer_candidate(bad,n,**args)
    assert t.authority.path.read_bytes()==before and t.witness.generation==generation and rig.events==events


def test_recover_answer_candidate_rejects_tool_decision(rig,terminal_store):
    import json,hashlib
    t=terminal_store
    def tool(*args):
        n,raw=rig.upstream(*args);payload=json.loads(raw)
        payload['choices'][0]['message']['content']='{"tool":"fleet.read","query":"status"}'
        raw=json.dumps(payload).encode();return replace(n,response_sha256=hashlib.sha256(raw).hexdigest()),raw
    rig.broker.upstream=tool;rig.invoke();a,_,n,_=t.records[0]
    rig.projection.revision="fixture-revision"
    events=list(rig.events);before=t.authority.path.read_bytes();generation=t.witness.generation
    with pytest.raises(AttemptDenied,match='recovery_requires_final_direct_answer'):
        t.store.recover_answer_candidate(a,n,projection=rig.projection,task_id=a.task_id,claim_id=a.claim_id,agent_id=a.agent_id)
    assert rig.events==events and t.authority.path.read_bytes()==before and t.witness.generation==generation


def test_slot_reconciliation_exact_epoch_and_independent_signature(rig,terminal_store):
    import hashlib,fcntl,os
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from assistx.core_native_transport import CoreSlotReconciliationVerifier,CoreBrokerHold,canonical,_SLOT_RECONCILIATION_DOMAIN
    t=terminal_store;rig.invoke();a,_,n,_=t.records[0];rig.projection.revision='fixture-revision'
    c=t.store.recover_answer_candidate(a,n,projection=rig.projection,task_id=a.task_id,claim_id=a.claim_id,agent_id=a.agent_id)
    key=Ed25519PrivateKey.generate();seen=[]
    def sign(body,deadline):
        seen.append(dict(body));return body,key.sign(_SLOT_RECONCILIATION_DOMAIN+canonical(body))
    def verifier(attest=sign,owner_key=key.public_key()):
        return CoreSlotReconciliationVerifier(ledger=rig.ledger,marker_directory=rig.markers,terminal_store=t.store,owner_key=owner_key,attest=attest)
    verify=verifier();before=rig.path.read_bytes();authority=t.authority.path.read_bytes();gen=t.witness.generation;events=list(rig.events)
    assert verify(a,n,c) is True and verify(a,n,c) is True
    assert seen[0]['challenge']!=seen[1]['challenge']
    assert seen[0]['slot_released'] is True and seen[0]['execution_quiescent'] is True
    assert rig.path.read_bytes()==before and t.authority.path.read_bytes()==authority and t.witness.generation==gen and rig.events==events
    old=seen[0];assert not verifier(lambda *_:(old,key.sign(_SLOT_RECONCILIATION_DOMAIN+canonical(old))))(a,n,c)
    assert not verifier(lambda body,_:(body,b'0'*64))(a,n,c)
    def mutate(body,_):
        body['execution_quiescent']=False;return body,key.sign(_SLOT_RECONCILIATION_DOMAIN+canonical(body))
    assert not verifier(mutate)(a,n,c)
    with pytest.raises(CoreBrokerHold):verifier(owner_key=t.witness.key.public_key())
    with pytest.raises(CoreBrokerHold):verifier(owner_key=rig.verifier.public_key)
    for k in ('task_id','claim_id','agent_id','correlation_id','request_sha256','physical_execution_id','response_sha256'):
        assert not verify(a,n,{**c,k:'wrong'})
    prefix=hashlib.sha256(rig.ledger.runtime_id.encode()).hexdigest()
    marker=rig.markers/f'{prefix}.slot-{n.slot}.inflight';lock=rig.markers/f'{prefix}.slot-{n.slot}.lock'
    marker.write_text('unresolved');assert not verify(a,n,c);assert marker.read_text()=='unresolved';marker.unlink()
    marker.symlink_to(rig.markers/'missing');assert not verify(a,n,c);assert marker.is_symlink();marker.unlink()
    with lock.open('rb') as handle:
        fcntl.flock(handle,fcntl.LOCK_EX|fcntl.LOCK_NB);assert not verify(a,n,c)
    lease=rig.ledger.acquire('successor','claim2');assert not verify(a,n,c);rig.ledger.release(lease)
    assert not verify(a,n,c) # even after successor release, the old epoch is not proven


def test_slot_reconciliation_lost_terminal_ack_remains_held(rig,terminal_store):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from assistx.core_native_transport import CoreSlotReconciliationVerifier,canonical,_SLOT_RECONCILIATION_DOMAIN
    t=terminal_store;advance=t.witness.advance;captured=[]
    def capture(*args):
        n,raw=rig.upstream(*args);captured.append((args[1],n,raw));return n,raw
    def lose(*args):
        if t.witness.generation==2:t.witness.mode='lost'
        return advance(*args)
    rig.broker.upstream=capture;t.witness.advance=lose
    with pytest.raises(MobileExecutionHold):rig.invoke()
    a,n,raw=captured[0];t.witness.mode=None;dst=t.authority.path.parent/'slot-recovery-candidate.sqlite'
    t.authority.export_candidate(dst)
    reopened=RecoverableWitnessedAttemptLedger(dst,t.authority.authority_id,t.authority.verifier,witness=t.witness,witness_key=t.witness.key.public_key(),capsule_directory=t.authority._capsules)
    store=CoreWitnessedTerminalStore(reopened,t.key);rig.projection.revision='fixture-revision'
    c=store.recover_answer_candidate(a,n,projection=rig.projection,task_id=a.task_id,claim_id=a.claim_id,agent_id=a.agent_id)
    key=Ed25519PrivateKey.generate();calls=[]
    def attest(body,_):calls.append(body);return body,key.sign(_SLOT_RECONCILIATION_DOMAIN+canonical(body))
    verify=CoreSlotReconciliationVerifier(ledger=rig.ledger,marker_directory=rig.markers,terminal_store=store,owner_key=key.public_key(),attest=attest)
    before=rig.path.read_bytes();markers=list(rig.markers.glob('*.inflight'));assert len(markers)==1 and occupied(rig)
    assert verify(a,n,c) is False and not calls
    assert occupied(rig) and rig.path.read_bytes()==before and list(rig.markers.glob('*.inflight'))==markers
