"""Hermetic checks for the stale-claim reaper's fail-closed return boundary.

No Neo4j container, Redis, or network is used: a fake session stands in for the
Neo4j session so these checks exercise ``_reap_stale_claims`` in isolation.
"""
from __future__ import annotations

from assistx import maintenance


class _FakeRecord(dict):
    """Only the ``reaped`` key is read by the helper under test."""


class _FakeSession:
    """Minimal stand-in that records the Cypher actually submitted."""

    def __init__(self, record):
        self._record = record
        self.queries = []

    def run(self, cypher, *args, **kwargs):
        self.queries.append(cypher)
        return self

    def single(self):
        return self._record


def test_missing_record_fails_closed_to_zero():
    session = _FakeSession(None)
    assert maintenance._reap_stale_claims(session) == 0
    assert session.queries == [maintenance._STALE_CLAIM_REAP_CYPHER]


def test_zero_count_stays_zero():
    session = _FakeSession(_FakeRecord(reaped=0))
    assert maintenance._reap_stale_claims(session) == 0
    assert session.queries == [maintenance._STALE_CLAIM_REAP_CYPHER]


def test_count_is_coerced_to_int():
    session = _FakeSession(_FakeRecord(reaped="3"))
    assert maintenance._reap_stale_claims(session) == 3
    assert isinstance(maintenance._reap_stale_claims(session), int)


def test_session_failure_is_not_swallowed_as_a_count():
    class _FailingSession:
        def run(self, cypher, *args, **kwargs):
            raise RuntimeError("session unavailable")

    try:
        maintenance._reap_stale_claims(_FailingSession())
    except RuntimeError:
        pass
    else:
        raise AssertionError("reaper helper swallowed a session failure")


def test_shared_cypher_guard_is_fail_closed():
    cypher = maintenance._STALE_CLAIM_REAP_CYPHER
    assert "coalesce(t.machine_authorized,false)=false" in cypher
    assert "['CLAIMED','RUNNING']" in cypher
    assert "='CLAIMED_PASSIVE'" in cypher
    for field in ("lease_expires_at_ts", "passive_claim_expires_at_ts"):
        assert f"t.{field} IS NOT NULL" in cypher
        assert f"t.{field}<timestamp()" in cypher
    assert "WITH t LIMIT 2000" in cypher
    assert "SET t.status='READY'" in cypher
