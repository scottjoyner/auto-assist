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


@pytest.mark.parametrize("digest,consumed_at,allowed",[
    ("a"*64,100,True),("a"*64,101,False),("b"*64,100,False),
    ("a"*64,0,False),("a"*64,99,True),
])
def test_terminal_consumed_attempt_binding_boundary(terminal_store,digest,consumed_at,allowed):
    from unittest.mock import Mock
    conn=Mock()
    conn.execute.return_value.fetchone.return_value=(digest,consumed_at)
    metadata=dict(request_key="exact",dispatch_sha256="a"*64,persisted_at_ms=100)
    if allowed:
        terminal_store.store._require_spend(conn,metadata)
    else:
        with pytest.raises(AttemptDenied,match="terminal_without_consumed_physical_attempt"):
            terminal_store.store._require_spend(conn,metadata)
    conn.execute.assert_called_once_with(
        "SELECT binding_digest,consumed_at_ms FROM dispatch_fences WHERE request_key=?",
        ("exact",))
