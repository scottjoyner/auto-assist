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
    {"owner_receipt":""},{"supply_generation":99},{"supply_slots":2},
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
