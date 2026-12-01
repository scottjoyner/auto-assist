"""Completion receipt unit and opt-in private-store tests."""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest
from test_rq_ownership_review import (
    identity,
    invoke,
    set_property,
    setup,
    snapshot,
)

from assistx.rq_completion import complete
from assistx.rq_ownership import claim

pytest_plugins = ["test_rq_ownership_review"]


@pytest.mark.parametrize(
    "outcome,result",
    [
        ("UNKNOWN", {}),
        ("DONE", {"n": float("nan")}),
        ("DONE", {1: "x"}),
        ("DONE", ("not", "json")),
        ("DONE", "x" * 65537),
    ],
)
def test_invalid_completion(outcome, result):
    session = Mock()
    with pytest.raises(ValueError):
        complete(session, identity(), outcome=outcome, result=result)
    session.execute_write.assert_not_called()


def test_uncertain_completion_not_success():
    session = Mock()
    session.execute_write.side_effect = RuntimeError("synthetic")
    assert (
        complete(session, identity(), outcome="DONE", result={}).disposition
        == "HOLD_UNCERTAIN"
    )


def prepare(stores):
    with stores[0].session(database="neo4j") as s:
        s.run(
            "CREATE CONSTRAINT IF NOT EXISTS FOR (r:RQCompletionReceipt) REQUIRE r.id IS UNIQUE"
        ).consume()
    i = setup(stores)
    assert invoke(stores, claim, i).disposition == "CLAIMED"
    return i


def count(stores, i):
    with stores[0].session(database="neo4j") as s:
        return s.run(
            "MATCH (t:Task {id:$id})-[:HAS_RQ_COMPLETION]->(r) RETURN count(r) AS n",
            id=i.reservation.task_id,
        ).single()["n"]


def test_real_completion_replay_and_conflicts(stores):
    i = prepare(stores)
    first = invoke(stores, complete, i, outcome="DONE", result={"b": 2, "a": 1})
    replay = invoke(stores, complete, i, outcome="DONE", result={"a": 1, "b": 2})
    assert first.disposition == "COMPLETED" and replay.disposition == "REPLAY"
    assert (first.receipt_id, first.result_digest, first.completed_at_ts) == (
        replay.receipt_id,
        replay.result_digest,
        replay.completed_at_ts,
    )
    assert (
        invoke(stores, complete, i, outcome="DONE", result={"a": 2}).disposition
        == "REJECTED"
    )
    assert (
        invoke(
            stores, complete, i, outcome="FAILED", result={"a": 1, "b": 2}
        ).disposition
        == "REJECTED"
    )
    assert count(stores, i) == 1
    assert snapshot(stores, i.reservation.task_id)["status"] == "RQ_COMPLETED"


def test_real_concurrent_completion_one_receipt(stores):
    i = prepare(stores)

    def attempt(n):
        return invoke(stores, complete, i, outcome="DONE", result={"n": n})

    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(attempt, range(12)))
    assert sum(x.disposition == "COMPLETED" for x in results) == 1
    assert sum(x.disposition == "REJECTED" for x in results) == 11
    assert count(stores, i) == 1


@pytest.mark.parametrize(
    "change", ["expired", "rival", "claim", "generation", "allocation", "paperclip"]
)
def test_real_invalid_completion_holds(stores, change):
    i = prepare(stores)
    task = i.reservation.task_id
    if change == "expired":
        set_property(stores, task, "SET t.rq_lease_until_ts=0")
    elif change == "rival":
        i = identity(task, i.publication_digest, "rival", i.claim_id)
    elif change == "claim":
        i = identity(task, i.publication_digest, i.worker, "wrong")
    elif change == "generation":
        set_property(stores, task, "SET t.execution_attempt=2")
    elif change == "allocation":
        set_property(
            stores,
            task,
            "CREATE (t)-[:HAS_ALLOCATION]->(:AllocationReservation {status:'ACTIVE'})",
        )
    else:
        set_property(
            stores,
            task,
            "CREATE (t)-[:DISPATCHED_AS]->(:Dispatch {paperclip_issue_id:'synthetic'})",
        )
    assert (
        invoke(stores, complete, i, outcome="DONE", result={}).disposition == "REJECTED"
    )
    assert count(stores, i) == 0


def test_real_failed_outcome_receipt_replay(stores):
    i = prepare(stores)
    first = invoke(
        stores, complete, i, outcome="FAILED", result={"reason": "synthetic"}
    )
    assert first.disposition == "COMPLETED" and first.outcome == "FAILED"
    assert (
        invoke(
            stores, complete, i, outcome="FAILED", result={"reason": "synthetic"}
        ).disposition
        == "REPLAY"
    )
    assert count(stores, i) == 1
