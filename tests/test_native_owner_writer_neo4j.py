"""Native owner writer qualification on a disposable Community graph."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import os

import pytest
from assistx import neo4j_client
from assistx.neo4j_client import Neo4jClient
from test_mobile_harness_delivery_neo4j import real_graph


def test_native_owner_writer_concurrent_retries(real_graph, monkeypatch):
    # real_graph has already checked explicit disposable opt-in, loopback,
    # an empty graph and schema, and inserted its cleanup marker.
    password = os.environ["ASSISTX_NATIVE_TEST_NEO4J_PASSWORD"]
    assert password
    client = Neo4jClient(uri=os.environ["ASSISTX_NATIVE_TEST_NEO4J_URI"],
                        user="neo4j", password=password, database="neo4j",
                        pool_size=8)
    a = {"owner_issuer": "disposable-idp", "owner_subject": "owner-a"}
    b = {**a, "owner_subject": "owner-b"}
    notifications = []
    monkeypatch.setattr(neo4j_client, "notify_task_created",
                        lambda **kw: notifications.append(kw["task_id"]))

    def write(owner, title="original"):
        return client.create_owned_task(
            title=title, task_type="interactive", status="READY",
            kind="native_harness_turn",
            required_capabilities=["llm", "native_harness_turn"],
            target_agent_id="fixture-executor", priority="interactive",
            payload={"prompt": title}, idempotency_key="same-retry-key",
            preemptible=False, max_migrations=0, owner=owner)

    migration = (Path(__file__).resolve().parents[1] /
                 "migrations/20261018_task_owner_unique.cypher").read_text()
    try:
        with pytest.raises(ValueError, match="uniqueness constraint missing"):
            write(a)
        with client._session() as s:
            assert s.run("MATCH (t:Task) RETURN count(t) AS n").single()["n"] == 0
            # Verify the actual migration against legacy ownerless rows.
            s.run("CREATE (:Task {id:'legacy-1'}), (:Task {id:'legacy-2'})").consume()
            s.run(migration).consume()
            s.run("CALL db.awaitIndexes(30)").consume()
        with ThreadPoolExecutor(max_workers=6) as pool:
            futures = [pool.submit(write, owner) for owner in [a, b] * 6]
            results = [future.result(timeout=30) for future in futures]
        ids_a = {r["task_id"] for r in results[::2]}
        ids_b = {r["task_id"] for r in results[1::2]}
        assert len(ids_a) == len(ids_b) == 1 and ids_a.isdisjoint(ids_b)
        assert sum(r["created"] for r in results) == 2
        assert sorted(notifications) == sorted(ids_a | ids_b)
        aid = next(iter(ids_a))
        # Change only the disposable task to emulate post-create progress;
        # this is not a claim-concurrency test.
        with client._session() as s:
            s.run("MATCH (t:Task {id:$id}) SET t.status='RUNNING'", id=aid).consume()
        assert write(a, title="changed") == {
            "task_id": aid, "created": False, "dispatch_id": None}
        with client._session() as s:
            row = s.run("MATCH (t:Task {id:$id}) RETURN t.title AS title, "
                        "t.status AS status, t.owner_subject AS owner, "
                        "t.payload_json AS payload", id=aid).single(strict=True)
            assert row["title"] == "original" and row["status"] == "RUNNING"
            assert row["owner"] == a["owner_subject"]
            assert row["payload"] == '{"prompt": "original"}'
            assert s.run("MATCH (t:Task) RETURN count(t) AS n, "
                         "count(t.owner_idempotency_key) AS keyed").single().data() == {
                             "n": 4, "keyed": 2}
        assert len(notifications) == 2
    finally:
        # Only this exact constraint is created by this test; preserve marker
        # and defer synthetic node cleanup to the fixture.
        with client._session() as s:
            s.run("DROP CONSTRAINT task_owner_idempotency_unique IF EXISTS").consume()
        client.close()
