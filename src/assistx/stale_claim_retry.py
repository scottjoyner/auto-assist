"""Shared stale-claim reaper, with opt-in bounded signal-request retries."""
from __future__ import annotations

import os


def signal_attempt_limit() -> int:
    """Zero retains legacy behavior; explicit positive limits require rollout review."""
    raw = os.getenv('ASSISTX_STALE_SIGNAL_MAX_ATTEMPTS', '0')
    value = int(raw)
    if not 0 <= value <= 10000:
        raise ValueError('invalid stale signal attempt limit')
    return value


# Obtain a node write lock before rechecking current state and expiry. The
# temporary property is removed in the same transaction, not durable metadata.
# A concurrent renewal or completion that won the lock is then not reaped.
REAP_QUERY = """
MATCH (t:Task)
WHERE toUpper(coalesce(t.status, '')) IN ['CLAIMED','RUNNING','CLAIMED_PASSIVE']
  AND coalesce(t.passive_claim_expires_at_ts, t.lease_expires_at_ts,
      coalesce(t.last_heartbeat_ts,t.last_heartbeat_at_ts,t.claimed_at_ts,0)+$lease*1000,0) < timestamp()
WITH t LIMIT 2000
SET t._stale_reap_write_lock = true
REMOVE t._stale_reap_write_lock
WITH t
WHERE toUpper(coalesce(t.status, '')) IN ['CLAIMED','RUNNING','CLAIMED_PASSIVE']
  AND coalesce(t.passive_claim_expires_at_ts,t.lease_expires_at_ts,
      coalesce(t.last_heartbeat_ts,t.last_heartbeat_at_ts,t.claimed_at_ts,0)+$lease*1000,0) < timestamp()
WITH t, ($signal_limit > 0 AND t.kind = 'signal_request'
         AND t.status IN ['CLAIMED','RUNNING']
         AND t.lease_expires_at_ts IS NOT NULL AND t.lease_expires_at_ts < timestamp()
         AND coalesce(t.execution_attempt,0) >= $signal_limit) AS exhausted,
     (coalesce(t.agent_loop_reserved,false) OR EXISTS {
       MATCH (g:TraceGroup)-[:FOR_TASK]->(t) WHERE g.agent_loop_nonce IS NOT NULL
     }) AS uncertain
SET t.status = CASE WHEN exhausted OR uncertain THEN 'REVIEW' ELSE 'READY' END,
    t.claimed_by = null, t.claimed_at_ts = null,
    t.lease_expires_at_ts = null, t.last_heartbeat_ts = null,
    t.last_passive_claim_result = CASE WHEN uncertain THEN 'expired_agent_loop_reconciliation_required' WHEN exhausted THEN 'expired_retry_budget_exhausted' ELSE 'expired_stale_reaped' END
FOREACH (_ IN CASE WHEN exhausted OR uncertain THEN [1] ELSE [] END |
    SET t.stale_claim_retry_hold = true,
        t.dead_lettered = true,
        t.dead_letter_reason = CASE WHEN uncertain THEN 'agent_loop_reconciliation_required' ELSE 'stale_claim_retry_budget_exhausted' END,
        t.dead_lettered_by = 'stale-claim-reaper',
        t.dead_lettered_at = datetime(), t.dead_lettered_at_ts = timestamp(),
        t.updated_at = datetime(), t.updated_at_ts = timestamp())
REMOVE t.passive_claim_id,t.passive_claim_agent_id,t.passive_claim_lease_id,
       t.passive_claim_mode,t.passive_claimed_at,t.passive_claimed_at_ts,t.passive_claim_expires_at_ts
RETURN count(t) AS reaped, sum(CASE WHEN exhausted OR uncertain THEN 1 ELSE 0 END) AS retry_held
"""


def reap_stale_claims(session):
    return session.run(REAP_QUERY, {'lease': int(os.getenv('STALE_CLAIM_REAP_SECONDS','600')),
                                   'signal_limit': signal_attempt_limit()}).single()
