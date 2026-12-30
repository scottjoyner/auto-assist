"""Opt-in real Neo4j terminal delivery contract, synthetic receipts only.

Run exclusively against a disposable empty database with the explicit test
marker. Never point this test at the production graph.
"""
import copy
import json
import os
import pytest
from test_mobile_harness_delivery import make_graph, observe
from test_mobile_harness_turns import OWNER, SECRET, AGENT
from assistx.mobile_harness_turns import observe_turn

@pytest.fixture
def real_graph():
    from neo4j import GraphDatabase
    uri = os.environ.get("ASSISTX_NATIVE_TEST_NEO4J_URI", "")
    if os.environ.get("ASSISTX_NATIVE_DISPOSABLE_GRAPH") != "1" or not uri.startswith("bolt://127.0.0.1:"):
        pytest.skip("explicit disposable loopback graph required")
    password = os.environ.get("ASSISTX_NATIVE_TEST_NEO4J_PASSWORD")
    driver = GraphDatabase.driver(uri, auth=("neo4j", password) if password else None)
    with driver.session(database="neo4j") as session:
        assert session.run("MATCH (n) RETURN count(n) AS n").single()["n"] == 0
        assert session.run("SHOW CONSTRAINTS YIELD name RETURN count(*) AS n").single()["n"] == 0
        session.run("CREATE (:NativeHarnessDisposableMarker {key:'fixture-only'})").consume()
    class Store:
        def _session(self):
            return driver.session(database="neo4j")
    try:
        yield Store()
    finally:
        with driver.session(database="neo4j") as session:
            # Refuse cleanup if marker disappeared; every node is a fixture.
            assert session.run("MATCH (:NativeHarnessDisposableMarker {key:'fixture-only'}) RETURN count(*) AS n").single()["n"] == 1
            session.run("MATCH (n) DETACH DELETE n").consume()
        driver.close()

def seed(store, row):
    with store._session() as s:
        s.run("CREATE (t:Task) SET t=$props",props=row["t"]).consume()
        for kind,label,rel in (("runs","AgentRun","EXECUTED_BY"),("outcomes","MemoryItem","RELATED_MEMORY")):
            for props in row[kind]:
                s.run(f"MATCH (t:Task {{id:$id}}) CREATE (t)-[:{rel}]->(n:{label}) SET n=$props",id=row["t"]["id"],props=props).consume()
        for props in row["groups"]:
            s.run("MATCH (t:Task {id:$id}) CREATE (g:TraceGroup)-[:FOR_TASK]->(t) SET g=$props",id=row["t"]["id"],props=props).consume()
        for props in row["events"]:
            s.run("MATCH (g:TraceGroup {correlation_id:$cid}) CREATE (g)-[:HAS_EVENT]->(e:TraceEvent) SET e=$props",cid=props["correlation_id"],props=props).consume()

def test_real_graph_completed_and_read_only(real_graph):
    fixture,w=make_graph()
    seed(real_graph,fixture.terminal)
    actual=observe(real_graph,w)
    assert actual==observe(fixture,w)
    assert actual["state"]=="completed" and actual["delivery"]["usage"]["total_tokens"]==26
    assert observe(real_graph,w)==actual
    with real_graph._session() as s:
        assert s.run("MATCH (n:Task) RETURN count(n) AS n").single()["n"]==1
        assert s.run("MATCH (n:AgentRun) RETURN count(n) AS n").single()["n"]==1
        assert s.run("MATCH (n:TraceEvent) RETURN count(n) AS n").single()["n"]==7
    other={**OWNER,"owner_subject":"foreign@example.invalid"}
    assert observe_turn(real_graph,owner=other,turn_id=w["turn_id"],secret=SECRET,agent_id=AGENT) is None

@pytest.mark.parametrize("mutation",["missing_run","duplicate_run","missing_outcome","duplicate_group","duplicate_relationship","missing_event","wrong_claim","tampered_usage"])
def test_real_graph_reject_incomplete_or_ambiguous_delivery(real_graph,mutation):
    fixture,w=make_graph()
    row=fixture.terminal
    if mutation=="missing_run":row["runs"]=[]
    elif mutation=="duplicate_run":row["runs"].append(copy.deepcopy(row["runs"][0]))
    elif mutation=="missing_outcome":row["outcomes"]=[]
    elif mutation=="duplicate_group":row["groups"].append(copy.deepcopy(row["groups"][0]))
    elif mutation=="missing_event":row["events"].pop(1)
    elif mutation=="wrong_claim":row["runs"][0]["claim_id"]="f"*32
    elif mutation=="tampered_usage":row["events"][1]["total_tokens"]=99
    seed(real_graph,row)
    if mutation=="duplicate_relationship":
        with real_graph._session() as s:
            s.run("MATCH (g:TraceGroup)-[:HAS_EVENT]->(e:TraceEvent) WITH g,e LIMIT 1 CREATE (g)-[:HAS_EVENT]->(e)").consume()
    result=observe(real_graph,w)
    assert result["state"]=="unconfirmed" and "delivery" not in result
