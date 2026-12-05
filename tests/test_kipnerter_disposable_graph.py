"""Opt-in real Cypher qualification against an empty disposable Neo4j.

Only runs on an explicitly supplied loopback high-port database with synthetic
credentials. Never reads the production configuration or deletes graph data.
"""
import os
import sys
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from assistx.agent_loop_trace_summary import enrich_index
from assistx.model_specific_agent_loop import Binding, Decision, ReportedUsage, run_loop
from assistx.model_specific_graph_journal import reserve_graph_journal
from assistx.mobile_trace_projection import project_index, read_index, read_timeline
from assistx.swarm_core import list_traces
from assistx import mobile_inference_receipts as receipts

MODEL="model:v1:"+"b"*32
CID="agentloop:"+"a"*64
DENIED="agentloop:"+"d"*64
ACCOUNT="tailscale:"+"c"*24
OTHER="tailscale:"+"e"*24
REQUEST="kmr:"+"f"*32


@pytest.mark.skipif(os.getenv("KIPNERTER_DISPOSABLE_GRAPH_TEST")!="1",
                    reason="requires isolated empty disposable Neo4j")
def test_real_graph_journal_index_timeline_and_account_receipt(monkeypatch):
    from neo4j import GraphDatabase
    uri=os.environ["KIPNERTER_DISPOSABLE_GRAPH_URI"]
    target=urlsplit(uri)
    assert target.scheme=="bolt" and target.hostname=="127.0.0.1"
    assert target.port is not None and 20000<=target.port<=65535
    assert not target.username and not target.password and not target.path and not target.query
    # A dedicated ephemeral database uses only the fixed synthetic password.
    driver=GraphDatabase.driver(uri,auth=("neo4j","synthetic-kipnerter-test-only"),
                                connection_timeout=5,max_transaction_retry_time=0)
    class Neo:
        def _session(self): return driver.session(database="neo4j")
        def close(self): pass
    try:
        driver.verify_connectivity()
        with driver.session(database="neo4j") as s:
            # Refuse to write to a nonempty graph. No cleanup/delete query.
            assert s.run("MATCH (n) RETURN count(n) AS n").single()["n"]==0
            for label,key in (("TraceGroup","correlation_id"),("TraceEvent","event_id")):
                s.run(f"CREATE CONSTRAINT IF NOT EXISTS FOR (n:{label}) REQUIRE n.{key} IS UNIQUE").consume()
            s.run("""CREATE (:Task {id:'synthetic-task',claim_id:'synthetic-claim',
                claimed_by:'synthetic-agent',status:'RUNNING',lease_expires_at_ts:timestamp()+120000})
                CREATE (:FleetProjectionState {name:'canonical',generation:1,status:'approved',
                expires_at_ts:timestamp()+120000})""").consume()
        def identity(cid):
            return {"correlation_id":cid,"profile":"qwen","model_handle":MODEL,
                    "task_id":"synthetic-task","claim_id":"synthetic-claim",
                    "agent_id":"synthetic-agent","projection_generation":1}
        def execute(cid,deny=False):
            emit=reserve_graph_journal(Neo,identity(cid))
            decisions=iter([Decision(tool="knowledge.read",query="synthetic query",
                                     usage=ReportedUsage(0,5,5)),
                            Decision(text="synthetic answer",usage=ReportedUsage(20,7,27))])
            deliveries=0
            def authorize(binding,op):
                nonlocal deliveries
                if op=="deliver":
                    deliveries+=1
                    if deny and deliveries==2:return False
                return True
            return run_loop(Binding(MODEL,"qwen"),"synthetic private prompt",cid,
                            authorize=authorize,invoke=lambda *_:next(decisions),
                            read_tool=lambda *_:"synthetic private evidence",emit=emit)
        assert execute(CID).status=="completed"
        assert execute(DENIED,deny=True).status=="denied"
        with pytest.raises(Exception):
            reserve_graph_journal(Neo,identity(CID))
        rows=[{"correlation_id":CID,"outcome":"open"},{"correlation_id":DENIED,"outcome":"completed"}]
        with driver.session(database="neo4j") as s:
            enrich_index(s,rows)
            assert rows[0]["outcome"]=="completed" and rows[1]["outcome"]=="failed"
            for row in rows:
                assert row["agent_loop"]["usage"]=={"prompt_tokens":20,"completion_tokens":12,"total_tokens":32}
                assert row["agent_loop"]["rounds_with_usage"]==2
                assert len(row["agent_rounds"])==2
            assert s.run("MATCH (t:TraceEvent) RETURN count(t) AS n").single()["n"]==15
            persisted=[dict(r["t"]) for r in s.run("MATCH (t:TraceEvent) RETURN t")]
            assert "synthetic private" not in str(persisted)
        monkeypatch.setitem(sys.modules,"assistx.neo4j_client",SimpleNamespace(Neo4jClient=Neo))
        # Qualify the actual production index query, not only its enrichment.
        monkeypatch.setenv("KIPNERTER_GATEWAY_TRACE_SURFACE","0")
        legacy=list_traces(Neo(),limit=25)
        assert legacy["total"]==2
        assert {row["correlation_id"]:row["outcome"] for row in legacy["traces"]}=={CID:"completed",DENIED:"failed"}
        assert all("agent_loop" not in row for row in legacy["traces"])
        monkeypatch.setenv("KIPNERTER_GATEWAY_TRACE_SURFACE","1")
        index=read_index(ACCOUNT)
        assert len(index["traces"])==2
        expected=project_index({"traces":rows},ACCOUNT)
        assert {row["correlation_id"]:row["agent_loop"] for row in index["traces"]}=={
            row["correlation_id"]:row["agent_loop"] for row in expected["traces"]}
        assert {row["correlation_id"]:row["outcome"] for row in index["traces"]}=={CID:"completed",DENIED:"failed"}
        for row in index["traces"]:
            timeline=read_timeline(row["correlation_id"],ACCOUNT)
            assert timeline["agent_loop"]==row["agent_loop"]
            assert timeline["agent_rounds"]==row["agent_rounds"]
            assert timeline["loop_outcome"]==row["outcome"]
        receipts.start(REQUEST,ACCOUNT,MODEL)
        payload={"choices":[{"finish_reason":"stop","message":{"role":"assistant","content":"synthetic private reply"}}],
                 "usage":{"prompt_tokens":0,"completion_tokens":4,"total_tokens":4}}
        assert receipts.finish(REQUEST,ACCOUNT,payload)=="completed"
        assert receipts.read(REQUEST,ACCOUNT)["usage"]["total_tokens"]==4
        assert receipts.read(REQUEST,OTHER) is None
        with pytest.raises(Exception):
            receipts.finish(REQUEST,ACCOUNT,payload)
        with driver.session(database="neo4j") as s:
            assert s.run("MATCH (g:TraceGroup) RETURN count(g) AS n").single()["n"]==3
            assert s.run("MATCH (t:TraceEvent) RETURN count(t) AS n").single()["n"]==17
            persisted=[dict(r["t"]) for r in s.run("MATCH (t:TraceEvent) RETURN t")]
            assert "synthetic private" not in str(persisted)
            print("real graph receipt: 3 groups, 17 unique events, 2 reconciled loops, 1 owner-isolated receipt")
        # Qualify actual Cypher preemption after the prior graph count assertions.
        from assistx.foreground_bound_loop_pause import request_targeted_foreground_pause
        from assistx.execution_control import ExecutionControlPlane
        with driver.session(database="neo4j") as s:
            s.run("""MATCH (t:Task {id:'synthetic-task'})
                SET t.owner_issuer='fixture',t.owner_subject='owner',t.priority='background',t.preemptible=true
                WITH t
                CREATE (g:TraceGroup {correlation_id:'agentloop:'+ $digest,
                    agent_loop_claim:t.claim_id,agent_loop_generation:1,current_state:'running'})
                CREATE (g)-[:FOR_TASK]->(t)
                CREATE (:Task {id:'foreground',status:'READY',priority:'interactive',
                    required_capabilities:['llm'],target_agent_id:'synthetic-agent',
                    owner_issuer:'fixture',owner_subject:'other'})""",digest="9"*64).consume()
        pressure=SimpleNamespace(projection_generation=1,total_slots=1,active_tasks=1,priority_ready=1)
        assert not request_targeted_foreground_pause(Neo(),pressure)
        with driver.session(database="neo4j") as s:
            s.run("MATCH (t:Task {id:'foreground'}) SET t.owner_subject='owner'").consume()
        assert request_targeted_foreground_pause(Neo(),pressure)
        assert not request_targeted_foreground_pause(Neo(),pressure)
        with driver.session(database="neo4j") as s:
            row=s.run("MATCH (t:Task {id:'synthetic-task'}) RETURN t.status AS status,t.claim_id AS claim,t.foreground_pause_request_id AS request").single()
            assert dict(row)=={"status":"PAUSING","claim":"synthetic-claim","request":"foreground"}
        assert not ExecutionControlPlane().checkpoint(Neo(),"synthetic-task","synthetic-agent","synthetic-claim",
            checkpoint={},progress=0,estimated_remaining_seconds=None,pause=True)["checkpointed"]
        assert ExecutionControlPlane().reconcile(Neo(),now_ms=9999999999999)["timed_out"]==0
        print("foreground pause: cross-owner refused, exact claim held, no automatic requeue")
        from assistx.foreground_bound_loop_release import ForegroundPauseRelease,QuiescenceProof,canonical,_DOMAIN
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        import time
        with driver.session(database="neo4j") as s:
            paused=s.run("MATCH (t:Task {id:'synthetic-task'}) RETURN t.preemption_requested_at_ts AS ms").single()["ms"]
        now=int(time.time()*1000)
        doc=dict(schema="assistx-foreground-claim-quiescence.v1",authority_id="fixture",authority_generation=1,
                 task_id="synthetic-task",claim_id="synthetic-claim",agent_id="synthetic-agent",
                 foreground_id="foreground",owner_issuer="fixture",owner_subject="owner",generation=1,
                 cid="agentloop:"+"9"*64,pause_requested_at_ms=paused,census_sha256="b"*64,
                 checkpoint_sha256="c"*64,issued_at_ms=now,expires_at_ms=now+10000)
        key=Ed25519PrivateKey.generate()
        release=ForegroundPauseRelease(authority_id="fixture",authority_generation=1,
            owner_key=key.public_key(),verify_census=lambda raw:raw==canonical(doc))
        def proof(d):
            raw=canonical(d)
            return QuiescenceProof(raw,key.sign(_DOMAIN+raw))
        assert not release.finalize(Neo(),proof({**doc,"claim_id":"different"}))
        assert release.finalize(Neo(),proof(doc))
        assert not release.finalize(Neo(),proof(doc))
        with driver.session(database="neo4j") as s:
            row=s.run("MATCH (t:Task {id:'synthetic-task'}) RETURN t.status AS status,t.claim_id AS claim,t.foreground_paused_claim_id AS prior").single()
            assert dict(row)=={"status":"PAUSED","claim":None,"prior":"synthetic-claim"}
        print("foreground release: signed exact claim retired once; background task remains PAUSED")
    finally:
        driver.close()
