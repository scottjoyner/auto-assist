"""Receipt lookup is read-only, not permission to execute a missing job."""

from unittest.mock import Mock

import pytest
from test_rq_completion_review import prepare
from test_rq_ownership_review import identity, invoke, set_property, snapshot

from assistx.rq_completion import complete
from assistx.rq_receipt_lookup import lookup_completion
from assistx.rq_reservation import ReservationIdentity

pytest_plugins = ["test_rq_ownership_review"]


def test_read_error_is_hold():
    session = Mock()
    session.execute_read.side_effect = RuntimeError("synthetic")
    i = identity()
    assert (
        lookup_completion(
            session, i.reservation, publication_digest=i.publication_digest
        ).disposition
        == "HOLD_UNCERTAIN"
    )
    session.execute_write.assert_not_called()


def test_missing_is_hold_and_read_only():
    session = Mock()
    tx = Mock()
    tx.run.return_value = []
    session.execute_read.side_effect = lambda fn: fn(tx)
    i = identity()
    assert (
        lookup_completion(
            session, i.reservation, publication_digest=i.publication_digest
        ).disposition
        == "HOLD_NO_RECEIPT"
    )
    session.execute_write.assert_not_called()


def test_duplicate_rows_hold():
    session = Mock()
    tx = Mock()
    tx.run.return_value = [{}, {}]
    session.execute_read.side_effect = lambda fn: fn(tx)
    i = identity()
    assert (
        lookup_completion(
            session, i.reservation, publication_digest=i.publication_digest
        ).disposition
        == "HOLD_INVALID_RECEIPT"
    )


def lookup(stores, i, *, digest=None, reservation=None):
    with stores[0].session(database="neo4j") as s:
        return lookup_completion(
            s,
            reservation or i.reservation,
            publication_digest=digest or i.publication_digest,
        )


@pytest.mark.parametrize("outcome", ["DONE", "FAILED"])
def test_real_receipt_after_job_and_marker_expiry(stores, outcome):
    i = prepare(stores)
    first = invoke(stores, complete, i, outcome=outcome, result={"count": 3})
    assert first.disposition == "COMPLETED"
    task = i.reservation.task_id
    before = snapshot(stores, task)
    q = stores[1]
    job = i.reservation.parameters()["job_id"]
    from assistx.rq_publication import marker_key

    q.connection.delete(q.job_class.key_for(job), marker_key(job))
    found = lookup(stores, i)
    assert found.disposition == "RECEIPT_FOUND"
    assert (
        found.receipt_id,
        found.result_digest,
        found.outcome,
        found.completed_at_ts,
    ) == (first.receipt_id, first.result_digest, first.outcome, first.completed_at_ts)
    assert snapshot(stores, task) == before


def test_real_inflight_is_not_retry_permission(stores):
    i = prepare(stores)
    before = snapshot(stores, i.reservation.task_id)
    assert lookup(stores, i).disposition == "HOLD_NO_RECEIPT"
    assert snapshot(stores, i.reservation.task_id) == before


@pytest.mark.parametrize("change", ["generation", "authority", "intent", "publication"])
def test_real_wrong_identity_holds(stores, change):
    i = prepare(stores)
    assert (
        invoke(stores, complete, i, outcome="DONE", result={}).disposition
        == "COMPLETED"
    )
    r = i.reservation
    if change == "publication":
        found = lookup(stores, i, digest="c" * 64)
    else:
        other = ReservationIdentity(
            r.task_id,
            2 if change == "generation" else r.generation,
            "c" * 64 if change == "intent" else r.intent_digest,
            "other" if change == "authority" else r.authority,
        )
        found = lookup(stores, i, reservation=other)
    assert found.disposition == "HOLD_NO_RECEIPT"


@pytest.mark.parametrize(
    "change", ["digest", "payload", "noncanonical", "missing_link", "stale_task"]
)
def test_real_corrupted_receipt_holds(stores, change):
    i = prepare(stores)
    assert (
        invoke(stores, complete, i, outcome="DONE", result={"a": 1}).disposition
        == "COMPLETED"
    )
    changes = {
        "digest": "MATCH (t)-[:HAS_RQ_COMPLETION]->(r) SET r.result_digest='bad'",
        "payload": "MATCH (t)-[:HAS_RQ_COMPLETION]->(r) SET r.result_json='{}'",
        "noncanonical": "MATCH (t)-[:HAS_RQ_COMPLETION]->(r) SET r.result_json='not-json'",
        "missing_link": "MATCH (t)-[rel:HAS_RQ_COMPLETION]->() DELETE rel",
        "stale_task": "SET t.execution_attempt=2",
    }
    set_property(stores, i.reservation.task_id, changes[change])
    before = snapshot(stores, i.reservation.task_id)
    assert lookup(stores, i).disposition == (
        "HOLD_NO_RECEIPT"
        if change in {"missing_link", "stale_task"}
        else "HOLD_INVALID_RECEIPT"
    )
    assert snapshot(stores, i.reservation.task_id) == before
