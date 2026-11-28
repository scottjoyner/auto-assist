"""Hermetic replay-fence tests (2026-11-28): fake session, no driver/DB/network.

Exercises the real Neo4jClient.complete_task idempotency branch only.
"""
from __future__ import annotations

import json

import pytest

from assistx.neo4j_client import Neo4jClient

AGENT = "node-a"
CLAIM = "claim-1"
SESSION = "session-1"
STATUS = "DONE"
SUMMARY = "checked"
RESULT = {"accepted": True}
RUN_ID = "run-1"
KEY = "complete-once:t1"


def task(**over):
    base = dict(id="t1", status=STATUS, completed_by=AGENT, claim_id=CLAIM,
                agent_session_id=SESSION, execution_attempt=1)
    base.update(over)
    return base


def run(**over):
    base = dict(id=RUN_ID, agent=AGENT, status=STATUS, claim_id=CLAIM,
                agent_session_id=SESSION, execution_attempt=1,
                summary=SUMMARY, result_json=json.dumps(RESULT))
    base.update(over)
    return base


def prior(t=None, r=None):
    return {"t": t if t is not None else task(),
            "r": r if r is not None else run(), "run_id": RUN_ID}


class FakeResult:
    def __init__(self, row):
        self.row = row
    def single(self):
        return self.row


class ReplayStore:
    """Injected graph state; records every Cypher call to prove read-only."""
    def __init__(self, priors):
        self.priors = priors
        self.queries = []
    def session(self):
        return self._Session(self)

    class _Session:
        def __init__(self, store):
            self.store = store
        def __enter__(self):
            return self
        def __exit__(self, *exc):
            return False
        def run(self, query, params=None):
            self.store.queries.append(query)
            if "completion_id:$completion_id" in query:
                return list(self.store.priors)
            return FakeResult(None)


def complete(priors, **over):
    neo = Neo4jClient.__new__(Neo4jClient)
    store = ReplayStore(priors)
    neo._session = store.session
    args = dict(task_id="t1", agent_id=AGENT, status=STATUS, summary=SUMMARY,
                result=RESULT, claim_id=CLAIM, session_id=SESSION,
                idempotency_key=KEY)
    args.update(over)
    return neo.complete_task(**args), store


def assert_read_only(store):
    assert store.queries, "expected the idempotency receipt lookup"
    assert all("completion_id:$completion_id" in q for q in store.queries), (
        "replay issued a write query: %r" % store.queries
    )


def test_identical_replay_is_read_only_receipt():
    receipt, store = complete([prior()])
    assert receipt["idempotent"] is True
    assert receipt["run_id"] == RUN_ID
    assert receipt["status"] == STATUS
    assert_read_only(store)


@pytest.mark.parametrize("name,priors,args", [
    ("run status changed", [prior(r=run(status="FAILED"))], {}),
    ("task status changed", [prior(t=task(status="CANCELLED"))], {}),
    ("different agent", [prior(r=run(agent="node-other"))], {}),
    ("missing claim", [prior()], {"claim_id": None}),
    ("blank claim", [prior()], {"claim_id": "   "}),
    ("forged claim", [prior()], {"claim_id": "forged"}),
    ("missing session", [prior()], {"session_id": None}),
    ("forged session", [prior()], {"session_id": "other"}),
    ("run claim rotated", [prior(r=run(claim_id="old"))], {}),
    ("task claim rotated", [prior(t=task(claim_id="old"))], {}),
    ("attempt not int", [prior(r=run(execution_attempt="1"))], {}),
    ("attempt zero", [prior(r=run(execution_attempt=0))], {}),
    ("attempt mismatch", [prior(r=run(execution_attempt=2))], {}),
    ("summary changed", [prior(r=run(summary="other"))], {}),
    ("result changed", [prior(r=run(result_json=json.dumps({"accepted": False})))], {}),
    ("duplicate keys", [prior(), prior()], {}),
    ("stale key after reclaim", [prior(t=task(status="CLAIMED", execution_attempt=2,
        completed_by=None, claim_id="new", agent_session_id="new"))], {}),
])
def test_mismatch_returns_none_without_writing(name, priors, args):
    receipt, store = complete(priors, **args)
    assert receipt is None, name
    assert_read_only(store)
