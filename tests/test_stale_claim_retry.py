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
