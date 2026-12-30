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


@pytest.mark.parametrize("offset,allowed",[(5000,True),(5001,False)])
def test_future_supply_clock_skew_boundary(offset,allowed):
    p,r,s=case()
    s["supply_time"]=s["now_ms"]+offset
    tx=Tx(s)
    assert (complete(tx,p,r) is not None)==allowed
    assert tx.commits==int(allowed)
    assert tx.rollbacks==int(not allowed)
    assert (m._COMMIT in [q for q,_ in tx.calls])==allowed
