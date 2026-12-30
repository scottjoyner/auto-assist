"""Real selected-accounting API qualification on a fresh disposable graph only.

Uses actual graph journal and mobile receipt writers, the production selected
query and reducer, and the existing trusted-peer ASGI test fixture. Synthetic
broker receipt metadata, not live model execution or physical attestation.
"""
import os
import sys
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from assistx import mobile_agent_routes as mobile
from assistx import mobile_inference_receipts as receipts
from assistx.execution_receipt_selection import read_selected
from assistx.model_specific_graph_journal import reserve_graph_journal
from test_mobile_trace_projection import client, OPERATOR

CID = "agentloop:" + "a"*64
SECOND = "agentloop:" + "b"*64
MISSING = "agentloop:" + "e"*64
REQUEST = "kmr:" + "c"*32
FOREIGN = "kmr:" + "d"*32
MODEL = "model:v1:" + "f"*32
ROUTER = "12345678-1234-4234-8234-123456789abc"
SECOND_ROUTER = "22345678-1234-4234-8234-123456789abc"
BINDING = dict(node_id="fixture-node", runtime_instance_id="fixture-runtime",
               model_instance_id=MODEL, provider_model="fixture-model", artifact_fingerprint="fixture-artifact")
USAGE = dict(prompt_tokens=8, completion_tokens=2, total_tokens=10)


@pytest.mark.skipif(os.getenv("KIPNERTER_DISPOSABLE_GRAPH_TEST") != "1",
                    reason="requires isolated empty disposable Neo4j")
def test_real_selected_receipt_accounting_route(monkeypatch):
    from neo4j import GraphDatabase
    uri = os.environ["KIPNERTER_DISPOSABLE_GRAPH_URI"]
    target = urlsplit(uri)
    assert target.scheme == "bolt" and target.hostname == "127.0.0.1"
    assert target.port is not None and 20000 <= target.port <= 65535
    assert not target.username and not target.password and not target.path and not target.query and not target.fragment
    driver = GraphDatabase.driver(uri, auth=("neo4j","synthetic-kipnerter-test-only"),
                                  connection_timeout=5,max_transaction_retry_time=0)
    class Neo:
        def _session(self): return driver.session(database="neo4j")
        def close(self): pass
    try:
        driver.verify_connectivity()
        with driver.session(database="neo4j") as s:
            assert s.run("MATCH (n) RETURN count(n) AS n").single()["n"] == 0
            for label,key in (("TraceGroup","correlation_id"),("TraceEvent","event_id")):
                s.run(f"CREATE CONSTRAINT IF NOT EXISTS FOR (n:{label}) REQUIRE n.{key} IS UNIQUE").consume()
            s.run("""CREATE (:Task {id:'synthetic-task',claim_id:'synthetic-claim',
                claimed_by:'synthetic-agent',status:'RUNNING',lease_expires_at_ts:timestamp()+120000})
                CREATE (:FleetProjectionState {name:'canonical',generation:1,status:'approved',
                expires_at_ts:timestamp()+120000})""").consume()

        def write_specialist(cid, router, usage):
            identity = dict(correlation_id=cid,profile="qwen",model_handle=MODEL,
                            task_id="synthetic-task",claim_id="synthetic-claim",
                            agent_id="synthetic-agent",projection_generation=1)
            emit = reserve_graph_journal(Neo,identity)
            base = dict(correlation_id=cid,profile="qwen",model_handle=MODEL,round=1)
            emit({**base,"stage":"inference_start"})
            evidence = dict(schema_version=1,source="trusted_broker_reported_completion",
                hardware_attested=False,correlation_id=cid,round=1,router_request_id=router,
                response_sha256="a"*64,**BINDING,usage=usage,
                usage_source="provider_reported" if usage is not None else None)
            emit({**base,"stage":"inference_completed",**(usage or {}),
                  "usage_source":"provider_reported" if usage is not None else None,
                  "completion_evidence":evidence,"payload":"synthetic private prompt"})
            emit({**base,"stage":"completed"})

        monkeypatch.setitem(sys.modules,"assistx.neo4j_client",SimpleNamespace(Neo4jClient=Neo))
        account = mobile._account_id("operator@example.com")
        other = mobile._account_id("chat@example.com")
        write_specialist(CID,ROUTER,USAGE)
        write_specialist(SECOND,SECOND_ROUTER,None)
        for request,owner in ((REQUEST,account),(FOREIGN,other)):
            receipts.start(request,owner,MODEL)
            attribution = dict(schema_version=1,source="router_observed_direct_completion",
                hardware_attested=False,mobile_request_id=request,requested_model_handle=MODEL,
                router_request_id=ROUTER,latency_ms=100,provider_id="fixture-provider",**BINDING)
            payload = {"choices":[{"finish_reason":"stop","message":{"role":"assistant",
                        "content":"synthetic private reply"}}],"usage":USAGE}
            assert receipts.finish(request,owner,payload,attribution=attribution) == "completed"

        c = client(monkeypatch)
        monkeypatch.setenv("KIPNERTER_EXECUTION_ACCOUNTING_ENABLED","1")
        monkeypatch.setenv("KIPNERTER_MOBILE_GRAPH_RECEIPTS","1")
        url = "/api/v1/traces/execution-accounting"
        def get(m="",s=""):
            return c.get(url,params={"mobile_ids":m,"specialist_ids":s},headers=OPERATOR)
        params = {"mobile_ids":REQUEST,"specialist_ids":CID+","+SECOND}
        response = c.get(url,params=params,headers=OPERATOR)
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "private, no-store"
        result = response.json()
        assert result == read_selected(account,[REQUEST],[CID,SECOND])
        assert result["selected_projections"] == 3
        assert result["completion_observations"] == 3
        assert result["unique_router_ids"] == 2
        assert result["counted_executions"] == 1
        assert result["duplicate_attributed_observations"] == 1
        assert result["missing_usage_router_ids"] == 1
        assert result["total_tokens"] == 10
        assert len(result["groups"]) == 1 and result["groups"][0]["executions"] == 1
        for private in (account,other,REQUEST,FOREIGN,CID,ROUTER,"synthetic private"):
            assert private not in response.text

        # Existing account-bound receipt and operator authorization must hold
        # in the actual Cypher query, not only at an HTTP fixture boundary.
        assert get(FOREIGN,CID).status_code == 503
        assert get(REQUEST,MISSING).status_code == 503
        assert get(REQUEST+","+REQUEST,CID).status_code == 422
        assert c.get(url,params=params,headers={"Tailscale-User-Login":"chat@example.com"}).status_code == 403
        monkeypatch.setenv("KIPNERTER_EVIDENCE_PROXY_PEERS","127.0.0.2")
        assert c.get(url,params=params,headers={**OPERATOR,"X-Forwarded-For":"127.0.0.2"}).status_code == 403
        monkeypatch.setenv("KIPNERTER_EVIDENCE_PROXY_PEERS","127.0.0.1")

        # Contradictory but independently valid usage must withhold the UUID.
        with driver.session(database="neo4j") as s:
            s.run("""MATCH (t:TraceEvent {event_id:$eid})
                     SET t.prompt_tokens=7,t.completion_tokens=3,t.total_tokens=10""",
                  eid=f"trace:{REQUEST}:mobile-terminal").consume()
        conflict = get(REQUEST,CID).json()
        assert conflict["conflicting_router_ids"] == 1 and conflict["total_tokens"] is None
        # A corrupted stored receipt is not legacy missing evidence.
        with driver.session(database="neo4j") as s:
            s.run("""MATCH (t:TraceEvent {event_id:$eid})
                     SET t.agent_completion_json='malformed'""",
                  eid=f"trace:{CID}:1:inference_completed").consume()
        assert get(REQUEST,CID).status_code == 503

        # The bounded query must reject the 101st event, not silently sum
        # a truncated trace. Only this newly created test graph is mutated.
        with driver.session(database="neo4j") as s:
            s.run("""MATCH (g:TraceGroup {correlation_id:$cid})
                     UNWIND range(1,98) AS i
                     CREATE (t:TraceEvent {event_id:'fixture-extra-'+toString(i),correlation_id:$cid,
                       event_type:'task.completed',source:'synthetic-test',ts_ms:timestamp()})
                     CREATE (g)-[:HAS_EVENT]->(t)""",cid=SECOND).consume()
            assert s.run("""MATCH (:TraceGroup {correlation_id:$cid})-[:HAS_EVENT]->(t)
                             RETURN count(t) AS n""",cid=SECOND).single()["n"] == 101
        assert get("",SECOND).status_code == 503
        print("real selected accounting: matching receipt dedup=10 tokens; unknown, conflict, owner isolation, malformed receipt, 101-event rejection PASS")
    finally:
        driver.close()
