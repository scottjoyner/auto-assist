from pathlib import Path
from unittest.mock import Mock

import pytest
from assistx.stale_claim_retry import REAP_QUERY, reap_stale_claims, signal_attempt_limit


def test_opt_in(monkeypatch):
    monkeypatch.delenv('ASSISTX_STALE_SIGNAL_MAX_ATTEMPTS', raising=False)
    assert signal_attempt_limit() == 0
    monkeypatch.setenv('ASSISTX_STALE_SIGNAL_MAX_ATTEMPTS', '8')
    assert signal_attempt_limit() == 8


@pytest.mark.parametrize('raw', ['-1','10001','garbage'])
def test_invalid_limit(raw, monkeypatch):
    monkeypatch.setenv('ASSISTX_STALE_SIGNAL_MAX_ATTEMPTS',raw)
    session=Mock()
    with pytest.raises(ValueError): reap_stale_claims(session)
    session.run.assert_not_called()


def test_shared_reaper_parameters(monkeypatch):
    monkeypatch.setenv('ASSISTX_STALE_SIGNAL_MAX_ATTEMPTS','8')
    monkeypatch.setenv('STALE_CLAIM_REAP_SECONDS','600')
    session=Mock()
    assert reap_stale_claims(session) is session.run.return_value.single.return_value
    session.run.assert_called_once_with(REAP_QUERY,{'lease':600,'signal_limit':8})


def test_query_rechecks_expiry_after_lock_and_limits_scope():
    after=REAP_QUERY.split('REMOVE t._stale_reap_write_lock',1)[1]
    assert 'WHERE toUpper' in after and '< timestamp()' in after
    assert "t.kind = 'signal_request'" in after
    assert 't.lease_expires_at_ts IS NOT NULL' in after
    assert "THEN 'REVIEW' ELSE 'READY'" in after
    assert 't.stale_claim_retry_hold = true' in after


def test_both_claim_paths_fence_held_tasks_and_reapers_share_query():
    root=Path(__file__).resolve().parents[1]/'src'/'assistx'
    assert (root/'maintenance.py').read_text().count('reap_stale_claims(s)')==2
    for name in ('neo4j_client.py','passive_claims.py'):
        assert 'coalesce(t.stale_claim_retry_hold,false)=false' in (root/name).read_text()


def test_reserved_model_loop_is_not_released():
    from assistx.model_specific_graph_journal import _RESERVE
    import inspect
    from assistx.swarm_core import release_expired_task_leases
    assert _RESERVE.index('SET task._stale_reap_write_lock') < _RESERVE.index('task.claim_id=$claim_id')
    assert 'coalesce(task.stale_claim_retry_hold,false)=false' in _RESERVE
    assert _RESERVE.index('MERGE (g)-[:FOR_TASK]->(task)') < _RESERVE.index('SET task.agent_loop_reserved = true')
    for query in (REAP_QUERY, inspect.getsource(release_expired_task_leases)):
        after = query.split('REMOVE t._stale_reap_write_lock', 1)[1]
        assert 'coalesce(t.agent_loop_reserved,false)' in after
        assert 'MATCH (g:TraceGroup)-[:FOR_TASK]->(t)' in after
        assert 'g.agent_loop_nonce IS NOT NULL' in after
        assert 'agent_loop_reconciliation_required' in after
        assert "THEN 'REVIEW' ELSE 'READY' END" in after
        assert 'stale_claim_retry_hold' in after
