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


def test_job_reap_error_fails_closed_without_auto_releasing(monkeypatch):
    """A reap failure must never auto-release a claim or abort retention.

    This exercises ``maintenance_job`` with fully injected state: no Neo4j
    container, Redis, or network is used. The reap is submitted through the one
    shared query with no caller-supplied parameters (server-authoritative time
    and owner authority), and if it raises, the count fails closed to zero while
    the independent retention pass still completes.
    """
    from assistx import neo4j_client

    class _Result:
        def __init__(self, record):
            self._record = record

        def single(self):
            return self._record

    class _JobSession:
        def __init__(self):
            self.calls = []

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def run(self, cypher, params=None):
            self.calls.append((cypher, params))
            if maintenance._STALE_CLAIM_REAP_CYPHER in cypher:
                raise RuntimeError("reap unavailable")
            if "DETACH DELETE t" in cypher:
                return _Result({"deleted": 1})
            if "DETACH DELETE m" in cypher:
                return _Result({"deleted": 2})
            raise AssertionError(f"unexpected query submitted: {cypher[:80]!r}")

    class _FakeNeo:
        def __init__(self, session):
            self._session_obj = session

        def _session(self):
            return self._session_obj

        def close(self):
            pass

    session = _JobSession()
    monkeypatch.setattr(neo4j_client, "Neo4jClient", lambda: _FakeNeo(session))
    monkeypatch.setattr(maintenance.answers_store, "rebuild_index", lambda: {"reindexed": 0})
    monkeypatch.setattr(maintenance, "_reschedule", lambda: None)

    result = maintenance.maintenance_job()

    # Reap failed closed, and retention ran despite the reap error.
    assert result["stale_claims_reaped"] == 0
    assert result["tasks_deleted"] == 1
    assert result["memory_deleted"] == 2
    assert result["answers_reindexed"] == 0

    # Exactly one reap was attempted, through the shared query only, with no
    # caller-controlled parameters (so no forged expiry or owner override).
    reap_calls = [c for c in session.calls if maintenance._STALE_CLAIM_REAP_CYPHER in c[0]]
    assert len(reap_calls) == 1
    assert reap_calls[0][1] is None
    assert len(session.calls) == 3
