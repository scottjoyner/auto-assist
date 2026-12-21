"""Offline transaction contract and isolated-graph integration qualification."""
import hashlib
import json
import time
from types import SimpleNamespace
from contextlib import nullcontext

import pytest

from assistx import core_graph_delivery as m
from assistx.core_endpoint_harnesses import resolve_projected_endpoint
from test_core_endpoint_harnesses import projected

def case():
    p=projected("local/inkling-2-mini")
    p.total_slots=1
    p.revision="fixture-revision"
    ep=resolve_projected_endpoint(p,"local/inkling-2-mini")
    content="Qualified engineering review"
    result=dict(model=ep.alias,provider_model=ep.policy.provider_model,node_id=ep.policy.node_id,
                runtime_instance_id=ep.runtime_id,model_instance_id=ep.model_instance_id,
                artifact_fingerprint=ep.artifact_fingerprint,execution_path="claim_bound_core_harness",
                content=content,content_sha256=hashlib.sha256(content.encode()).hexdigest(),
                exit_code=0,harness_rounds=1)
    now=int(time.time()*1000)
    state=dict(generation=p.generation,revision=p.revision,approval="approved",
               approval_expiry=now+60000,owner_receipt="a"*64,supply_generation=p.generation,
               supply_slots=1,supply_time=now,task_status="RUNNING",claim_id="claim",
               agent_id="worker",execution_attempt=1,task_expiry=now+60000,now_ms=now)
    return p,result,state

class Tx:
    def __init__(self,state,*,missing=None,commit_error=False):
        self.state=state
        self.missing=missing
        self.commit_error=commit_error
        self.calls=[]
        self.commits=0
        self.rollbacks=0
    def run(self,q,params):
        self.calls.append((q,dict(params)))
        if q==self.missing:row=None
        elif q in (m._LOCK_PROJECTION,m._LOCK_SUPPLY,m._LOCK_TASK):
            row={"id":str(len(self.calls))}
        elif q==m._STATE:row=self.state
        elif q==m._COMMIT:row={"t":{"id":"task","status":"DONE"},"run_id":"run","memory_item_id":"memory"}
        else:raise AssertionError(q)
        return SimpleNamespace(single=lambda **kw:row)
    def commit(self):
        self.commits+=1
        if self.commit_error:raise OSError("lost commit acknowledgement")
    def rollback(self):self.rollbacks+=1

def neo_for(tx):
    session=SimpleNamespace(begin_transaction=lambda **kw:nullcontext(tx))
    return SimpleNamespace(_session=lambda:nullcontext(session))

def complete(tx,p,r):
    return m.complete_core_task(neo_for(tx),task_id="task",agent_id="worker",claim_id="claim",projection=p,result=r)

def test_transaction_lock_order_and_delivery_bindings():
    p,r,s=case();tx=Tx(s)
    assert complete(tx,p,r)["run_id"]=="run"
    assert [q for q,_ in tx.calls]==[m._LOCK_PROJECTION,m._LOCK_SUPPLY,m._LOCK_TASK,m._STATE,m._COMMIT]
    assert tx.commits==1 and tx.rollbacks==0
    params=tx.calls[-1][1]
    assert [params[k] for k in ("projection_id","supply_id","task_node_id")]==["1","2","3"]
    assert params["owner_receipt"]==s["owner_receipt"]
    assert json.loads(params["result_json"])["claim_id"]=="claim"
    assert params["completion_id"]=="safe-fleet/complete/task/claim"
    assert "datetime.realtime().epochMillis" in m._COMMIT

@pytest.mark.parametrize("change",[
    {"generation":99},{"revision":"changed"},{"approval":"revoked"},
    {"owner_receipt":""},{"owner_receipt":"g"*64},{"owner_receipt":"a"*63},{"owner_receipt":True},{"supply_generation":99},{"supply_slots":2},
    {"claim_id":"other"},{"agent_id":"other"},{"task_status":"DONE"},
    {"execution_attempt":0},{"execution_attempt":True},
    {"supply_time":1},{"approval_expiry":1},{"task_expiry":1},
])
def test_invalid_locked_state_never_creates_run(change):
    p,r,s=case();tx=Tx({**s,**change})
    assert complete(tx,p,r) is None
    assert tx.commits==0 and tx.rollbacks==1
    assert m._COMMIT not in [q for q,_ in tx.calls]

@pytest.mark.parametrize("missing",[m._LOCK_PROJECTION,m._LOCK_SUPPLY,m._LOCK_TASK,m._COMMIT])
def test_absent_row_rolls_back(missing):
    p,r,s=case();tx=Tx(s,missing=missing)
    assert complete(tx,p,r) is None
    assert tx.commits==0 and tx.rollbacks==1

def test_lost_commit_ack_not_retried():
    p,r,s=case();tx=Tx(s,commit_error=True)
    with pytest.raises(OSError,match="lost commit"):
        complete(tx,p,r)
    assert tx.commits==1 and [q for q,_ in tx.calls].count(m._COMMIT)==1

def test_graph_core_publication_once_and_rejects_revoked_generation(seeded_neo4j):
    neo=seeded_neo4j
    p,r,s=case()
    # The seeded fixture is a dedicated throwaway test graph. Never run this
    # against the production database.
    with neo._session() as session:
        session.run("""CREATE (p:FleetProjectionState {name:'canonical',generation:$generation,
                     revision:$revision,status:'approved',expires_at_ts:$approval_expiry,
                     owner_approval_receipt_sha256:$owner_receipt})
                     CREATE (w:WorkSupplyState {name:'canonical',projection_generation:$generation,
                     total_slots:1,generated_at_ts:$supply_time})
                     CREATE (t:Task {id:'core-delivery-a',status:'RUNNING',claim_id:'claim',
                     claimed_by:'worker',execution_attempt:1,lease_expires_at_ts:$task_expiry})
                     CREATE (u:Task {id:'core-delivery-b',status:'RUNNING',claim_id:'claim',
                     claimed_by:'worker',execution_attempt:1,lease_expires_at_ts:$task_expiry})""",s).consume()
    args=dict(agent_id="worker",claim_id="claim",projection=p,result=r)
    assert neo.complete_core_task(task_id="core-delivery-a",**args)["status"]=="DONE"
    assert neo.complete_core_task(task_id="core-delivery-a",**args) is None
    with neo._session() as session:
        session.run("MATCH (p:FleetProjectionState {name:'canonical'}) SET p.generation=p.generation+1").consume()
    assert neo.complete_core_task(task_id="core-delivery-b",**args) is None
    with neo._session() as session:
        a=session.run("""MATCH (t:Task {id:'core-delivery-a'})-[:EXECUTED_BY]->(r:AgentRun)
                         RETURN count(r) AS count""").single()["count"]
        b=session.run("MATCH (t:Task {id:'core-delivery-b'}) RETURN t.status AS status").single()["status"]
        assert a==1 and b=="RUNNING"


def test_graph_generation_writer_wins_before_delivery_lock(seeded_neo4j):
    import threading
    neo=seeded_neo4j
    p,r,s=case()
    with neo._session() as session:
        session.run("""CREATE (p:FleetProjectionState {name:'canonical',generation:$generation,
                     revision:$revision,status:'approved',expires_at_ts:$approval_expiry,
                     owner_approval_receipt_sha256:$owner_receipt})
                     CREATE (w:WorkSupplyState {name:'canonical',projection_generation:$generation,
                     total_slots:1,generated_at_ts:$supply_time})
                     CREATE (t:Task {id:'core-delivery-race',status:'RUNNING',claim_id:'claim',
                     claimed_by:'worker',execution_attempt:1,lease_expires_at_ts:$task_expiry})""",s).consume()
    started=threading.Event()
    finished=threading.Event()
    observed=[]
    def publish():
        try:
            started.set()
            observed.append(neo.complete_core_task(task_id="core-delivery-race",agent_id="worker",
                                                   claim_id="claim",projection=p,result=r))
        except Exception as exc:
            observed.append(exc)
        finally:
            finished.set()
    with neo._session() as session:
        with session.begin_transaction(timeout=10) as writer:
            writer.run("MATCH (p:FleetProjectionState {name:'canonical'}) SET p.generation=p.generation+1").consume()
            thread=threading.Thread(target=publish,daemon=True)
            thread.start()
            assert started.wait(2)
            # A publication cannot read the old generation and commit while
            # the authoritative generation writer holds its node lock.
            assert not finished.wait(0.25)
            writer.commit()
    thread.join(12)
    assert observed==[None]
    with neo._session() as session:
        row=session.run("""MATCH (t:Task {id:'core-delivery-race'})
                           OPTIONAL MATCH (t)-[:EXECUTED_BY]->(r:AgentRun)
                           RETURN t.status AS status,count(r) AS runs""").single()
        assert row["status"]=="RUNNING" and row["runs"]==0


def test_readback_requires_exact_generated_ids_and_content():
    p,r,s=case()
    tx=Tx(s,commit_error=True)
    reads=[]
    def read(q,params):
        reads.append((q,dict(params)))
        row={"t":{"id":params["task_id"],"status":"DONE","completed_by":params["agent_id"],
                  "claim_id":params["claim_id"],"result_json":params["result_json"]},
             "run_id":params["run_id"],"memory_item_id":params["memory_id"]}
        return SimpleNamespace(single=lambda **kw:row)
    neo=SimpleNamespace(_session=lambda:nullcontext(SimpleNamespace(
        begin_transaction=lambda **kw:nullcontext(tx),run=read)))
    result=m.complete_core_task(neo,task_id="task",agent_id="worker",claim_id="claim",projection=p,result=r)
    assert result["reconciled_acknowledgement"] is True
    assert tx.commits==1 and len(reads)==1
    assert reads[0][0]==m._READBACK
    assert reads[0][1]["run_id"]==tx.calls[-1][1]["run_id"]


@pytest.mark.parametrize("mismatch",["run_id","memory_item_id","result_json","claim_id","missing","unavailable"])
def test_lost_ack_with_mismatched_or_missing_readback_remains_uncertain(mismatch):
    p,r,s=case()
    tx=Tx(s,commit_error=True)
    reads=[]
    def read(q,params):
        reads.append(q)
        if mismatch=="unavailable":raise ConnectionError("readback unavailable")
        row={"t":{"id":params["task_id"],"status":"DONE","completed_by":params["agent_id"],
                  "claim_id":params["claim_id"],"result_json":params["result_json"]},
             "run_id":params["run_id"],"memory_item_id":params["memory_id"]}
        if mismatch=="missing":row=None
        elif mismatch in ("run_id","memory_item_id"):row[mismatch]="other"
        else:row["t"][mismatch]="other"
        return SimpleNamespace(single=lambda **kw:row)
    neo=SimpleNamespace(_session=lambda:nullcontext(SimpleNamespace(
        begin_transaction=lambda **kw:nullcontext(tx),run=read)))
    with pytest.raises(OSError,match="lost commit"):
        m.complete_core_task(neo,task_id="task",agent_id="worker",claim_id="claim",projection=p,result=r)
    assert tx.commits==1 and reads==[m._READBACK]


def test_real_graph_lost_ack_after_successful_commit(seeded_neo4j):
    neo=seeded_neo4j
    p,r,s=case()
    with neo._session() as session:
        session.run("""CREATE (p:FleetProjectionState {name:'canonical',generation:$generation,
                     revision:$revision,status:'approved',expires_at_ts:$approval_expiry,
                     owner_approval_receipt_sha256:$owner_receipt})
                     CREATE (w:WorkSupplyState {name:'canonical',projection_generation:$generation,
                     total_slots:1,generated_at_ts:$supply_time})
                     CREATE (t:Task {id:'core-delivery-lost-ack',status:'RUNNING',claim_id:'claim',
                     claimed_by:'worker',execution_attempt:1,lease_expires_at_ts:$task_expiry})""",s).consume()
    class LostAck:
        def __init__(self,tx): self.tx=tx
        def __enter__(self): self.tx.__enter__();return self
        def __exit__(self,*a): return self.tx.__exit__(*a)
        def __getattr__(self,k): return getattr(self.tx,k)
        def commit(self):
            self.tx.commit()
            raise OSError("synthetic lost commit acknowledgement")
    class Session:
        def __init__(self,s):self.s=s
        def __enter__(self):self.s.__enter__();return self
        def __exit__(self,*a):return self.s.__exit__(*a)
        def __getattr__(self,k):return getattr(self.s,k)
        def begin_transaction(self,**kw):return LostAck(self.s.begin_transaction(**kw))
    wrapper=SimpleNamespace(_session=lambda:Session(neo._session()))
    out=m.complete_core_task(wrapper,task_id="core-delivery-lost-ack",agent_id="worker",
                             claim_id="claim",projection=p,result=r)
    assert out["reconciled_acknowledgement"] is True
    with neo._session() as session:
        row=session.run("""MATCH (t:Task {id:'core-delivery-lost-ack'})
          OPTIONAL MATCH (t)-[:EXECUTED_BY]->(r:AgentRun)
          OPTIONAL MATCH (t)-[:RELATED_MEMORY]->(m:MemoryItem)
          RETURN t.status AS status,count(DISTINCT r) AS runs,count(DISTINCT m) AS memories""").single()
        assert dict(row)=={"status":"DONE","runs":1,"memories":1}

@pytest.mark.parametrize("phase",[m._LOCK_PROJECTION,m._LOCK_SUPPLY,m._LOCK_TASK,m._STATE,m._COMMIT])
def test_precommit_failure_never_attempts_readback_or_retry(phase):
    p,r,s=case()
    tx=Tx(s)
    run=tx.run
    def broken(q,params):
        if q==phase:
            tx.calls.append((q,dict(params)))
            raise OSError("injected before commit")
        return run(q,params)
    tx.run=broken
    reads=[]
    def read(q,params):
        reads.append(q)
        pytest.fail("readback without attempted commit")
    neo=SimpleNamespace(_session=lambda:nullcontext(SimpleNamespace(
        begin_transaction=lambda **kw:nullcontext(tx),run=read)))
    with pytest.raises(OSError,match="injected before commit"):
        m.complete_core_task(neo,task_id="task",agent_id="worker",claim_id="claim",projection=p,result=r)
    assert tx.commits==0 and not reads
    assert [q for q,_ in tx.calls].count(phase)==1

@pytest.mark.parametrize("delta,allowed",[(5000,True),(5001,False),(-120000,True),(-120001,False)])
def test_supply_clock_exact_boundaries(delta,allowed):
    p,r,s=case()
    s["supply_time"]=s["now_ms"]+delta
    params={"generation":p.generation,"revision":p.revision,"slots":1,
            "projection_expiry":p.expires_at_ms,"freshness_ms":120000,
            "claim_id":"claim","agent_id":"worker"}
    assert m._state_valid(s,params) is allowed


@pytest.mark.parametrize("duplicate", ["run", "memory"])
def test_real_graph_lost_ack_duplicate_relationship_stays_uncertain(seeded_neo4j, duplicate):
    """Duplicate edges to the SAME node must not be collapsed during readback."""
    neo = seeded_neo4j
    p, r, state = case()
    with neo._session() as session:
        session.run("""CREATE (p:FleetProjectionState {name:'canonical',generation:$generation,
            revision:$revision,status:'approved',expires_at_ts:$approval_expiry,
            owner_approval_receipt_sha256:$owner_receipt})
            CREATE (w:WorkSupplyState {name:'canonical',projection_generation:$generation,
            total_slots:1,generated_at_ts:$supply_time})
            CREATE (:Task {id:'core-delivery-duplicate-edge',status:'RUNNING',claim_id:'claim',
            claimed_by:'worker',execution_attempt:1,lease_expires_at_ts:$task_expiry})""", state).consume()
    commits = []
    reads = []

    class LostAck:
        def __init__(self, tx): self.tx = tx
        def __enter__(self): self.tx.__enter__(); return self
        def __exit__(self, *args): return self.tx.__exit__(*args)
        def __getattr__(self, key): return getattr(self.tx, key)
        def commit(self):
            self.tx.commit()
            commits.append(True)
            # Synthetic graph only: simulate an ambiguous relationship after
            # the successful write, before the acknowledgement is recovered.
            query = ("MATCH (t:Task {id:'core-delivery-duplicate-edge'})-[:EXECUTED_BY]->(n:AgentRun) "
                     "CREATE (t)-[:EXECUTED_BY]->(n)" if duplicate == "run" else
                     "MATCH (t:Task {id:'core-delivery-duplicate-edge'})-[:RELATED_MEMORY]->(n:MemoryItem) "
                     "CREATE (t)-[:RELATED_MEMORY]->(n)")
            with neo._session() as session:
                session.run(query).consume()
            raise OSError("synthetic ambiguous acknowledgement")

    class Session:
        def __init__(self, session): self.session = session
        def __enter__(self): self.session.__enter__(); return self
        def __exit__(self, *args): return self.session.__exit__(*args)
        def begin_transaction(self, **kwargs): return LostAck(self.session.begin_transaction(**kwargs))
        def run(self, query, params):
            reads.append(query)
            return self.session.run(query, params)

    wrapper = SimpleNamespace(_session=lambda: Session(neo._session()))
    with pytest.raises(OSError, match="synthetic ambiguous acknowledgement"):
        m.complete_core_task(wrapper, task_id="core-delivery-duplicate-edge", agent_id="worker",
                             claim_id="claim", projection=p, result=r)
    assert commits == [True] and reads == [m._READBACK]
    with neo._session() as session:
        row = session.run("""MATCH (t:Task {id:'core-delivery-duplicate-edge'})
            CALL { WITH t MATCH (t)-[e:EXECUTED_BY]->(r:AgentRun)
                   RETURN count(e) AS run_edges,count(DISTINCT r) AS runs }
            CALL { WITH t MATCH (t)-[e:RELATED_MEMORY]->(n:MemoryItem)
                   RETURN count(e) AS memory_edges,count(DISTINCT n) AS memories }
            RETURN t.status AS status,run_edges,runs,memory_edges,memories""").single(strict=True)
        assert dict(row) == {"status":"DONE", "runs":1, "memories":1,
                             "run_edges":2 if duplicate == "run" else 1,
                             "memory_edges":2 if duplicate == "memory" else 1}


# Exercise the recovery composition against a genuinely witnessed, encrypted
# local fixture response and the existing transaction test double. No graph
# or physical effect is available to the recovery function itself.
from test_core_physical_broker import rig  # noqa: F401
from test_core_witnessed_terminal import terminal_store  # noqa: F401


def test_recovered_publication_requires_independent_checks_and_live_owner(rig,terminal_store):
    from assistx.inference_attempt_ledger import AttemptDenied
    t=terminal_store;rig.invoke();attempt,_,terminal,_=t.records[0]
    p=rig.projection;p.revision="fixture-revision";p.total_slots=1
    token=rig.signer.encode(rig.claims)
    _,_,state=case();state.update(claim_id=attempt.claim_id,agent_id=attempt.agent_id,
        owner_issuer=rig.claims['owner_issuer'],owner_subject=rig.claims['owner_subject'],
        task_expiry=rig.claims['exp']*1000+1000,retry_hold=False)
    before=t.authority.path.read_bytes();generation=t.witness.generation;events=list(rig.events)
    def invoke(tx,**changes):
        kw=dict(store=t.store,attempt=attempt,terminal=terminal,token=token,projection=p,
                validate_answer=lambda a,n,c:c['answer']=='ok',verify_slot_reconciled=lambda *_:True)
        return m.complete_recovered_core_task(neo_for(tx),**{**kw,**changes})
    for check in ('validate_answer','verify_slot_reconciled'):
        for denied in (None,lambda *_:False,lambda *_:1):
            tx=Tx(state)
            with pytest.raises(AttemptDenied):invoke(tx,**{check:denied})
            assert tx.calls==[]
    for patch in ({'owner_subject':'other'},{'owner_issuer':'other'},{'retry_hold':True},
                  {'task_status':'REVIEW'},{'task_expiry':1},{'task_expiry':rig.claims['exp']*1000-1},
                  {'claim_id':'other'},{'revision':'changed'}):
        tx=Tx({**state,**patch});assert invoke(tx) is None and tx.commits==0
        assert m._COMMIT not in [q for q,_ in tx.calls]
    bad_token=rig.signer.encode({**rig.claims,'scopes':['inference']})
    tx=Tx(state)
    with pytest.raises(AttemptDenied):invoke(tx,token=bad_token)
    assert not tx.calls
    def mutate(a,n,c):
        c['answer']='substituted';return True
    tx=Tx(state);assert invoke(tx,validate_answer=mutate)['status']=='DONE'
    params=tx.calls[-1][1];result=json.loads(params['result_json'])
    assert result['content']=='ok' and result['recovered_response'] is True
    assert result['recovery_evidence']['response_sha256']==terminal.response_sha256
    assert result['recovery_evidence']['physical_execution_id']==terminal.execution_id
    assert params['recovery'] is True and tx.commits==1
    assert t.authority.path.read_bytes()==before and t.witness.generation==generation and rig.events==events


def test_real_recovered_publication_races(rig,terminal_store):
    """Actual Neo4j locks; synthetic terminal and independent verifier fixtures."""
    import os,threading
    from neo4j import GraphDatabase
    uri=os.environ.get('ASSISTX_NATIVE_TEST_NEO4J_URI','')
    password=os.environ.get('ASSISTX_NATIVE_TEST_NEO4J_PASSWORD','')
    if os.environ.get('ASSISTX_NATIVE_DISPOSABLE_GRAPH')!='1' or not uri.startswith('bolt://127.0.0.1:') or not password:
        pytest.skip('explicit disposable loopback graph required')
    with GraphDatabase.driver(uri,auth=('neo4j',password),connection_timeout=2,max_transaction_retry_time=0) as driver:
        def session():return driver.session(database='neo4j')
        neo=SimpleNamespace(_session=session)
        with session() as s:
            assert s.run('MATCH (n) RETURN count(n) AS n').single(strict=True)['n']==0
        t=terminal_store;rig.invoke();attempt,_,terminal,_=t.records[0]
        p=rig.projection;p.revision='race-fixture';p.total_slots=1
        token=rig.signer.encode(rig.claims)
        now=int(time.time()*1000);expiry=rig.claims['exp']*1000+1000
        with session() as s:
            s.run("CREATE (:FleetProjectionState {name:'canonical',generation:$g,revision:$rev,status:'approved',expires_at_ts:$exp,owner_approval_receipt_sha256:$pin}),(:WorkSupplyState {name:'canonical',projection_generation:$g,total_slots:1,generated_at_ts:$now}),(:Task {id:$task,status:'RUNNING',claim_id:$claim,claimed_by:$agent,owner_issuer:$issuer,owner_subject:$owner,execution_attempt:1,lease_expires_at_ts:$lease,agent_loop_reserved:true})",g=p.generation,rev=p.revision,exp=p.expires_at_ms,pin='a'*64,now=now,task=attempt.task_id,claim=attempt.claim_id,agent=attempt.agent_id,issuer=rig.claims['owner_issuer'],owner=rig.claims['owner_subject'],lease=expiry).consume()
        def publish():
            return m.complete_recovered_core_task(neo,store=t.store,attempt=attempt,terminal=terminal,token=token,projection=p,validate_answer=lambda a,n,c:c['answer']=='ok',verify_slot_reconciled=lambda *_:True)
        def state():
            with session() as s:
                return dict(s.run("MATCH (t:Task {id:$task}) OPTIONAL MATCH (t)-[:EXECUTED_BY]->(r:AgentRun) OPTIONAL MATCH (t)-[:RELATED_MEMORY]->(m:MemoryItem) RETURN t.status AS status,count(DISTINCT r) AS runs,count(DISTINCT m) AS memories",task=attempt.task_id).single(strict=True))
        def writer_wins(query,reset):
            started=threading.Event();finished=threading.Event();out=[]
            def worker():
                started.set()
                try:out.append(publish())
                except BaseException as e:out.append(e)
                finally:finished.set()
            with session() as s:
                with s.begin_transaction(timeout=10) as tx:
                    tx.run(query,task=attempt.task_id).consume()
                    th=threading.Thread(target=worker,daemon=True);th.start()
                    assert started.wait(2) and not finished.wait(.3)
                    tx.commit()
                th.join(12);assert not th.is_alive() and out==[None],repr(out)
                assert state()['runs']==state()['memories']==0
                s.run(reset,task=attempt.task_id,owner=rig.claims['owner_subject'],expiry=expiry).consume()
        writer_wins("MATCH (t:Task {id:$task}) SET t.owner_subject='other'","MATCH (t:Task {id:$task}) SET t.owner_subject=$owner")
        writer_wins("MATCH (t:Task {id:$task}) SET t.lease_expires_at_ts=1,t.status='REVIEW',t.stale_claim_retry_hold=true","MATCH (t:Task {id:$task}) SET t.lease_expires_at_ts=$expiry,t.status='RUNNING',t.stale_claim_retry_hold=false")
        writer_wins("MATCH (p:FleetProjectionState {name:'canonical'}) SET p.status='revoked'","MATCH (p:FleetProjectionState {name:'canonical'}) SET p.status='approved'")
        # Publish simultaneously; the task lock permits one graph commit.
        barrier=threading.Barrier(2);out=[]
        def compete():
            try:barrier.wait(3);out.append(publish())
            except BaseException as e:out.append(e)
        before=t.authority.path.read_bytes();generation=t.witness.generation;events=list(rig.events)
        threads=[threading.Thread(target=compete,daemon=True) for _ in range(2)]
        for th in threads:th.start()
        for th in threads:th.join(12)
        assert all(not th.is_alive() for th in threads) and len(out)==2 and sum(isinstance(x,dict) for x in out)==1 and sum(x is None for x in out)==1,repr(out)
        assert state()==dict(status='DONE',runs=1,memories=1)
        assert publish() is None
        assert t.authority.path.read_bytes()==before and t.witness.generation==generation and rig.events==events


@pytest.mark.parametrize("extra",[{"recovered_response":True},{"recovered_response":False},{"recovery_evidence":{}}])
def test_ordinary_publication_rejects_recovery_metadata(extra):
    p,r,s=case();tx=Tx(s)
    with pytest.raises(ValueError,match="independent recovery entrypoint"):
        complete(tx,p,{**r,**extra})
    assert not tx.calls and tx.commits==0
