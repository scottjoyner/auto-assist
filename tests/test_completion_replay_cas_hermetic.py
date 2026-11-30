"""Hermetic completion-replay CAS proof using injected graph state (no DB).

The sibling test_backend_completion_replay_cas.py needs a disposable Neo4j
container. This test exercises the *same* production ``complete_task`` replay
branch with an in-memory fake session: every record is injected, no driver is
constructed and no service is contacted. It pins the "fail closed on a missing
CAS witness" invariant documented in BACKEND_TERMINAL_REPLAY_FENCE_20261103.md
-- a legacy AgentRun without a stored execution_attempt must never be
retroactively promoted into an authorized, idempotent completion.
"""
from __future__ import annotations

import json

from assistx.neo4j_client import Neo4jClient


AGENT = "node-a"
SESSION = "sess-1"
CLAIM = "claim-1"
TASK_ID = "hermetic-replay-cas"
SUMMARY = "Checked source and verified changes"
RESULT = {"accepted": True, "review": "source checked"}
KEY = "complete-once:" + TASK_ID

# The replay-read query is the only statement the CAS branch should issue.
_REPLAY_QUERY_MARKERS = ("LIMIT 2", "completion_id")


class _FakeSession:
    """Injected session: returns prepared records, records every statement."""

    def __init__(self, priors):
        self._priors = priors
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def run(self, cypher, params=None):
        self.calls.append((cypher, params))
        if all(marker in cypher for marker in _REPLAY_QUERY_MARKERS):
            return list(self._priors)
        # Any other statement would be a graph write; return nothing.
        return []


class _FakeDriver:
    def __init__(self, session):
        self._session = session

    def session(self, database=None):
        return self._session


def _client_with_injected_state(priors):
    """Build a client without __init__ so no driver/network object exists."""
    session = _FakeSession(priors)
    client = object.__new__(Neo4jClient)
    client.driver = _FakeDriver(session)
    client.database = None
    return client, session


def _injected_prior(*, with_attempt):
    """Task and run agree on every field; only the attempt witness varies."""
    run = {
        "id": "run-1",
        "agent": AGENT,
        "status": "DONE",
        "claim_id": CLAIM,
        "agent_session_id": SESSION,
        "summary": SUMMARY,
        "result_json": json.dumps(RESULT),
    }
    if with_attempt:
        run["execution_attempt"] = 1
    task = {
        "id": TASK_ID,
        "status": "DONE",
        "completed_by": AGENT,
        "claim_id": CLAIM,
        "agent_session_id": SESSION,
        "execution_attempt": 1,
    }
    return [{"t": task, "r": run, "run_id": "run-1"}]


def _replay(client):
    return client.complete_task(
        task_id=TASK_ID,
        agent_id=AGENT,
        status="DONE",
        summary=SUMMARY,
        result=RESULT,
        claim_id=CLAIM,
        session_id=SESSION,
        idempotency_key=KEY,
    )


def test_replay_fails_closed_on_missing_attempt_witness_without_writing():
    # Control: a fully witnessed receipt is returned read-only, no second
    # statement is issued. This proves the harness reaches the CAS predicate.
    control_client, control_session = _client_with_injected_state(
        _injected_prior(with_attempt=True)
    )
    receipt = _replay(control_client)
    assert receipt is not None
    assert receipt["idempotent"] is True
    assert receipt["run_id"] == "run-1"
    assert len(control_session.calls) == 1  # only the replay lookup

    # Invariant: drop only the run's execution_attempt while the Task keeps a
    # valid attempt and every other field matches. A legacy, unwitnessed run
    # must be denied, and denial must issue no write at all.
    deny_client, deny_session = _client_with_injected_state(
        _injected_prior(with_attempt=False)
    )
    assert _replay(deny_client) is None
    assert len(deny_session.calls) == 1  # no SET/CREATE/MERGE after denial
