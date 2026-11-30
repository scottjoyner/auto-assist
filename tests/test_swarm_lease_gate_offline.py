"""Hermetic pin of the pre-graph ownership gate in ``set_task_lease``.

The companion suite ``tests/test_swarm_task_ownership_fences.py`` exercises the
same fence against a disposable Neo4j container and cannot run offline. This
file pins the pure Python gate that runs *before* any graph access: an invalid
lease duration or a blank/wrong-type owner token is refused with zero calls to
``neo._session()``, while boundary-valid durations and exact owner tokens are
forwarded unchanged into the ownership-fenced write.

No Docker, Neo4j, network, credentials or live state are involved.
"""

from __future__ import annotations

import pytest

from assistx.swarm_core import set_task_lease

VALID = {
    "agent_id": "research-node",
    "session_id": "session-123",
    "claim_id": "claim-abc",
}


class _NoDbNeo:
    """Sentinel graph client: reaching the graph is an immediate failure."""

    def __init__(self):
        self.session_calls = 0

    def _session(self):
        self.session_calls += 1
        raise AssertionError("set_task_lease reached the graph before refusing invalid ownership")


class _RecordingSession:
    def __init__(self, record):
        self._record = record

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def run(self, cypher, params):
        self._record["cypher"] = cypher
        self._record["params"] = dict(params)
        return self

    def single(self):
        return None  # no live claim matched: False, but only after the gate passed


class _RecordingNeo:
    def __init__(self):
        self.record = {}

    def _session(self):
        return _RecordingSession(self.record)


@pytest.mark.parametrize("bad", [0, -1, 901, True, False, 1.5, "60", None])
def test_invalid_lease_duration_refused_before_graph_access(bad):
    neo = _NoDbNeo()
    assert set_task_lease(neo, "t-1", lease_seconds=bad, **VALID) is False
    assert neo.session_calls == 0


@pytest.mark.parametrize(
    "field,bad",
    [
        ("agent_id", None),
        ("agent_id", ""),
        ("agent_id", "   "),
        ("agent_id", 123),
        ("session_id", None),
        ("session_id", " \t "),
        ("session_id", b"session"),
        ("claim_id", None),
        ("claim_id", ""),
        ("claim_id", "\n"),
        ("claim_id", 7),
    ],
)
def test_invalid_owner_token_refused_before_graph_access(field, bad):
    neo = _NoDbNeo()
    tokens = dict(VALID)
    tokens[field] = bad
    assert set_task_lease(neo, "t-1", lease_seconds=120, **tokens) is False
    assert neo.session_calls == 0


@pytest.mark.parametrize("duration", [1, 900])
def test_boundary_duration_and_exact_owner_reach_fenced_write(duration):
    neo = _RecordingNeo()
    assert set_task_lease(neo, "t-1", lease_seconds=duration, **VALID) is False
    assert neo.record["params"] == {
        "task_id": "t-1",
        "agent_id": "research-node",
        "session_id": "session-123",
        "claim_id": "claim-abc",
        "lease_seconds": duration,
    }
    cypher = neo.record["cypher"]
    assert "coalesce(t.machine_authorized,false)=false" in cypher
    assert "t.claimed_by=$agent_id" in cypher
    assert "t.agent_session_id=$session_id" in cypher
    assert "t.claim_id=$claim_id" in cypher
