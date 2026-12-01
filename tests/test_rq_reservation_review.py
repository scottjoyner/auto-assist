"""Pure contracts plus opt-in isolated Neo4j transaction tests."""

import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest

from assistx.rq_reservation import ReservationIdentity, acknowledge, hold, reserve

DIGEST = "a" * 64
OTHER = "b" * 64


@pytest.mark.parametrize(
    "authority,digest", [("", DIGEST), ("a b", DIGEST), ("a", "bad"), ("a", "A" * 64)]
)
def test_identity_rejects_invalid_metadata(authority, digest):
    with pytest.raises(ValueError):
        ReservationIdentity("task", 1, digest, authority).parameters()


def test_uncertain_graph_transaction_fails_closed():
    session = Mock()
    session.execute_write.side_effect = RuntimeError("synthetic")
    assert (
        reserve(
            session, ReservationIdentity("task", 1, DIGEST, "authority")
        ).disposition
        == "HOLD_UNCERTAIN"
    )


def test_ack_requires_positive_publication_disposition():
    session = Mock()
    assert (
        acknowledge(
            session,
            ReservationIdentity("task", 1, DIGEST, "authority"),
            publication_digest=OTHER,
            disposition="HOLD_PREPARED",
        ).disposition
        == "REJECTED"
    )
    session.execute_write.assert_not_called()


@pytest.fixture
def graph():
    if os.getenv("ASSISTX_RESERVATION_FIXTURE") != "1":
        pytest.skip("requires private disposable Neo4j fixture")
    neo4j = pytest.importorskip("neo4j")
    driver = neo4j.GraphDatabase.driver(
        "bolt://graph-fixture:7687",
        auth=("neo4j", os.environ["FIXTURE_PASSWORD"]),
        connection_timeout=2,
        max_transaction_retry_time=2,
        max_connection_pool_size=8,
    )
    try:
        with driver.session(database="neo4j") as s:
            s.run(
                "CREATE CONSTRAINT IF NOT EXISTS FOR (t:Task) REQUIRE t.id IS UNIQUE"
            ).consume()
        yield driver
    finally:
        driver.close()


def seed(graph, **props):
    task = uuid.uuid4().hex
    data = {"id": task, "status": "READY", "required_capabilities": ["script"], **props}
    with graph.session(database="neo4j") as s:
        s.run("CREATE (t:Task) SET t=$data", data=data).consume()
    return task


def invoke(graph, fn, ident, **kwargs):
    with graph.session(database="neo4j") as s:
        return fn(s, ident, **kwargs)


def state(graph, task):
    with graph.session(database="neo4j") as s:
        return dict(s.run("MATCH (t:Task {id:$id}) RETURN t", id=task).single()["t"])


def test_real_twelve_competing_reservations(graph):
    task = seed(graph)

    def attempt(i):
        return invoke(
            graph, reserve, ReservationIdentity(task, 1, DIGEST, f"owner-{i}")
        )

    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(attempt, range(12)))
    assert sum(r.disposition == "RESERVED" for r in results) == 1
    assert sum(r.disposition == "REJECTED" for r in results) == 11
    assert state(graph, task)["execution_attempt"] == 1


def test_real_replay_ack_and_hold(graph):
    task = seed(graph)
    i = ReservationIdentity(task, 1, DIGEST, "authority")
    assert invoke(graph, reserve, i).disposition == "RESERVED"
    assert invoke(graph, reserve, i).disposition == "REPLAY"
    assert (
        invoke(
            graph, acknowledge, i, publication_digest=OTHER, disposition="PUBLISHED"
        ).status
        == "RQ_PUBLISHED"
    )
    assert (
        invoke(
            graph, acknowledge, i, publication_digest=OTHER, disposition="REPLAY"
        ).disposition
        == "ACKNOWLEDGED"
    )
    assert (
        invoke(
            graph, acknowledge, i, publication_digest=DIGEST, disposition="REPLAY"
        ).disposition
        == "REJECTED"
    )
    assert invoke(graph, hold, i, reason="HOLD_UNCERTAIN").status == "RQ_HOLD"
    assert invoke(graph, reserve, i).disposition == "HOLD"
    assert (
        invoke(
            graph, acknowledge, i, publication_digest=OTHER, disposition="PUBLISHED"
        ).disposition
        == "REJECTED"
    )
    assert state(graph, task)["status"] == "RQ_HOLD"


@pytest.mark.parametrize(
    "props",
    [
        {"status": "CLAIMED"},
        {"status": "RUNNING"},
        {"status": "PROPOSED"},
        {"required_capabilities": ["llm"]},
        {"required_capabilities": ["script", "llm"]},
        {"required_capabilities": []},
        {"target_agent_id": "other"},
        {"claim_id": "prior"},
        {"execution_attempt": 1},
    ],
)
def test_real_ineligible_task_unchanged(graph, props):
    task = seed(graph, **props)
    before = state(graph, task)
    assert (
        invoke(
            graph, reserve, ReservationIdentity(task, 1, DIGEST, "authority")
        ).disposition
        == "REJECTED"
    )
    assert state(graph, task) == before


@pytest.mark.parametrize("relation", ["allocation", "paperclip"])
def test_real_external_authority_blocks(graph, relation):
    task = seed(graph)
    query = (
        "MATCH (t:Task {id:$id}) CREATE (t)-[:HAS_ALLOCATION]->(:AllocationReservation {status:'ACTIVE'})"
        if relation == "allocation"
        else "MATCH (t:Task {id:$id}) CREATE (t)-[:DISPATCHED_AS]->(:Dispatch {paperclip_issue_id:'synthetic'})"
    )
    with graph.session(database="neo4j") as s:
        s.run(query, id=task).consume()
    assert (
        invoke(
            graph, reserve, ReservationIdentity(task, 1, DIGEST, "authority")
        ).disposition
        == "REJECTED"
    )


def test_real_stale_and_conflicting_identity(graph):
    task = seed(graph)
    i = ReservationIdentity(task, 1, DIGEST, "authority")
    assert invoke(graph, reserve, i).disposition == "RESERVED"
    for other in [
        ReservationIdentity(task, 2, DIGEST, "authority"),
        ReservationIdentity(task, 1, OTHER, "authority"),
        ReservationIdentity(task, 1, DIGEST, "other"),
    ]:
        assert invoke(graph, reserve, other).disposition == "REJECTED"
        assert (
            invoke(
                graph,
                acknowledge,
                other,
                publication_digest=OTHER,
                disposition="PUBLISHED",
            ).disposition
            == "REJECTED"
        )
        assert (
            invoke(graph, hold, other, reason="HOLD_UNCERTAIN").disposition
            == "REJECTED"
        )
