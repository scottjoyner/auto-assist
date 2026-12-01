"""Pure contracts and opt-in isolated Redis/Neo4j ownership tests."""

import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest

from assistx.rq_ownership import WorkerIdentity, claim, expire, renew
from assistx.rq_publication import marker_key, publish_reserved_job
from assistx.rq_reservation import ReservationIdentity, acknowledge, reserve

DIGEST = "a" * 64
OTHER = "b" * 64


def identity(task="task", digest=OTHER, worker="worker", token="claim"):
    return WorkerIdentity(
        ReservationIdentity(task, 1, DIGEST, "authority"), digest, worker, token
    )


@pytest.mark.parametrize("lease", [0, 999, True, 900001])
def test_invalid_lease(lease):
    with pytest.raises(ValueError):
        claim(Mock(), Mock(), identity(), lease_ms=lease)


@pytest.mark.parametrize(
    "worker,token", [("", "claim"), ("worker", ""), ("a b", "claim")]
)
def test_invalid_worker_identity(worker, token):
    with pytest.raises(ValueError):
        identity(worker=worker, token=token).parameters()


def test_redis_error_does_not_reach_graph():
    session, queue = Mock(), Mock()
    queue.connection.eval.side_effect = RuntimeError("synthetic")
    assert claim(session, queue, identity()).disposition == "HOLD_PUBLICATION"
    session.execute_write.assert_not_called()


@pytest.fixture
def stores():
    if os.getenv("ASSISTX_OWNERSHIP_FIXTURE") != "1":
        pytest.skip("requires private disposable graph and Redis")
    neo4j = pytest.importorskip("neo4j")
    redis = pytest.importorskip("redis")
    rq = pytest.importorskip("rq")
    driver = neo4j.GraphDatabase.driver(
        "bolt://graph-fixture:7687",
        auth=("neo4j", os.environ["FIXTURE_PASSWORD"]),
        connection_timeout=2,
        max_transaction_retry_time=2,
        max_connection_pool_size=8,
    )
    client = redis.Redis(host="redis-fixture", port=6379, socket_timeout=2)
    queue = rq.Queue("fixture-" + uuid.uuid4().hex, connection=client)
    try:
        with driver.session(database="neo4j") as s:
            s.run(
                "CREATE CONSTRAINT IF NOT EXISTS FOR (t:Task) REQUIRE t.id IS UNIQUE"
            ).consume()
        yield driver, queue
    finally:
        driver.close()
        client.close()


def setup(stores, *, ack=True):
    driver, queue = stores
    task = uuid.uuid4().hex
    rid = ReservationIdentity(task, 1, DIGEST, "authority")
    with driver.session(database="neo4j") as s:
        s.run(
            "CREATE (:Task {id:$id,status:'READY',required_capabilities:['script']})",
            id=task,
        ).consume()
        assert reserve(s, rid).disposition == "RESERVED"
        p = publish_reserved_job(
            queue, task_id=task, generation=1, function="builtins.sum", args=([1, 2],)
        )
        assert p.disposition == "PUBLISHED"
        if ack:
            assert (
                acknowledge(
                    s, rid, publication_digest=p.digest, disposition=p.disposition
                ).disposition
                == "ACKNOWLEDGED"
            )
    return identity(task, p.digest)


def invoke(stores, fn, ident, **kwargs):
    driver, queue = stores
    with driver.session(database="neo4j") as s:
        if fn is claim:
            return fn(s, queue, ident, **kwargs)
        return fn(s, ident, **kwargs)


def set_property(stores, task, query):
    with stores[0].session(database="neo4j") as s:
        s.run("MATCH (t:Task {id:$id}) " + query, id=task).consume()


def snapshot(stores, task):
    with stores[0].session(database="neo4j") as s:
        return dict(s.run("MATCH (t:Task {id:$id}) RETURN t", id=task).single()["t"])


def test_real_concurrent_claim_and_replay(stores):
    i = setup(stores)

    def attempt(n):
        return invoke(
            stores,
            claim,
            identity(
                i.reservation.task_id, i.publication_digest, f"worker-{n}", f"claim-{n}"
            ),
        )

    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(attempt, range(12)))
    assert sum(x.disposition == "CLAIMED" for x in results) == 1
    assert sum(x.disposition == "REJECTED" for x in results) == 11
    winner = next(n for n, x in enumerate(results) if x.disposition == "CLAIMED")
    same = identity(
        i.reservation.task_id,
        i.publication_digest,
        f"worker-{winner}",
        f"claim-{winner}",
    )
    assert invoke(stores, claim, same).disposition == "REJECTED"
    assert snapshot(stores, i.reservation.task_id)["rq_worker"] == same.worker


def test_real_unacknowledged_publication_denied(stores):
    i = setup(stores, ack=False)
    assert invoke(stores, claim, i).disposition == "REJECTED"
    assert snapshot(stores, i.reservation.task_id)["status"] == "RQ_RESERVED"


@pytest.mark.parametrize(
    "marker",
    ["prepared", "missing", "wrong_digest", "expiring", "wrong_origin", "missing_job"],
)
def test_real_incomplete_or_conflicting_publication_denied(stores, marker):
    i = setup(stores)
    q = stores[1]
    job = i.reservation.parameters()["job_id"]
    key = marker_key(job)
    if marker == "prepared":
        q.connection.set(key, "PREPARED:" + i.publication_digest)
    elif marker == "missing":
        q.connection.delete(key)
    elif marker == "wrong_digest":
        q.connection.set(key, "PUBLISHED:" + OTHER)
    elif marker == "expiring":
        q.connection.expire(key, 60)
    elif marker == "wrong_origin":
        q.connection.hset(q.job_class.key_for(job), "origin", "different-queue")
    else:
        q.connection.delete(q.job_class.key_for(job))
    before = snapshot(stores, i.reservation.task_id)
    assert invoke(stores, claim, i).disposition == "HOLD_PUBLICATION"
    assert snapshot(stores, i.reservation.task_id) == before


def test_real_graph_digest_mismatch_denied(stores):
    i = setup(stores)
    set_property(
        stores, i.reservation.task_id, "SET t.rq_publication_digest='" + OTHER + "'"
    )
    assert invoke(stores, claim, i).disposition == "REJECTED"


def test_real_renew_and_expiry_hold(stores):
    i = setup(stores)
    assert invoke(stores, claim, i).disposition == "CLAIMED"
    assert invoke(stores, renew, i).disposition == "RENEWED"
    rival = identity(i.reservation.task_id, i.publication_digest, "rival", i.claim_id)
    assert invoke(stores, renew, rival).disposition == "REJECTED"
    assert invoke(stores, expire, i).disposition == "REJECTED"
    set_property(stores, i.reservation.task_id, "SET t.rq_lease_until_ts=0")
    assert invoke(stores, renew, i).disposition == "REJECTED"
    assert invoke(stores, expire, i).disposition == "HOLD"
    assert invoke(stores, claim, rival).disposition == "REJECTED"
    assert snapshot(stores, i.reservation.task_id)["status"] == "RQ_HOLD"


def test_real_new_allocation_after_reservation_denied(stores):
    i = setup(stores)
    set_property(
        stores,
        i.reservation.task_id,
        "CREATE (t)-[:HAS_ALLOCATION]->(:AllocationReservation {status:'ACTIVE'})",
    )
    assert invoke(stores, claim, i).disposition == "REJECTED"


@pytest.mark.parametrize(
    "field,value",
    [
        ("data", b"tampered"),
        ("timeout", b"999"),
        ("description", b"tampered"),
        ("success_callback_name", b"unexpected"),
        ("meta", b"unexpected"),
    ],
)
def test_real_tampered_serialized_job_denied(stores, field, value):
    i = setup(stores)
    q = stores[1]
    key = q.job_class.key_for(i.reservation.parameters()["job_id"])
    q.connection.hset(key, field, value)
    before = snapshot(stores, i.reservation.task_id)
    assert invoke(stores, claim, i).disposition == "HOLD_PUBLICATION"
    assert snapshot(stores, i.reservation.task_id) == before


def test_real_started_job_runtime_fields_allowed(stores):
    i = setup(stores)
    q = stores[1]
    key = q.job_class.key_for(i.reservation.parameters()["job_id"])
    q.connection.hset(
        key,
        mapping={
            "status": "started",
            "worker_name": "fixture-worker",
            "started_at": "fixture-time",
            "last_heartbeat": "fixture-time",
        },
    )
    assert invoke(stores, claim, i).disposition == "CLAIMED"


def test_real_missing_serialized_field_denied(stores):
    i = setup(stores)
    q = stores[1]
    q.connection.hdel(
        q.job_class.key_for(i.reservation.parameters()["job_id"]), "timeout"
    )
    assert invoke(stores, claim, i).disposition == "HOLD_PUBLICATION"
