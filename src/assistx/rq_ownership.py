"""Review-only worker ownership for reserved RQ tasks.

The trusted caller must bind the queue and graph to the same authorized
deployment. No execution, lease reassignment or external effects occur here.
Redis publication evidence and graph transitions are not one transaction.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from .rq_publication import _digest_fields, marker_key
from .rq_reservation import ReservationIdentity, ReservationResult, _digest, _transition

VERIFY_PUBLICATION = """
local mt=redis.call('TYPE',KEYS[1]).ok
local jt=redis.call('TYPE',KEYS[2]).ok
if mt~='string' or jt~='hash' then return 'HOLD_PUBLICATION' end
if redis.call('TTL',KEYS[1])~=-1 then return 'HOLD_PUBLICATION' end
if redis.call('GET',KEYS[1])~='PUBLISHED:'..ARGV[1] then
  return 'HOLD_PUBLICATION'
end
if redis.call('HGET',KEYS[2],'origin')~=ARGV[2] then
  return 'HOLD_PUBLICATION'
end
local status=redis.call('HGET',KEYS[2],'status')
if status~='queued' and status~='started' then return 'HOLD_PUBLICATION' end
if redis.call('HLEN',KEYS[2])~=15 then return 'HOLD_PUBLICATION' end
-- Bound the snapshot before transferring binary job fields.
local keys=redis.call('HKEYS',KEYS[2])
for _,k in ipairs(keys) do
  if #k>64 or redis.call('HSTRLEN',KEYS[2],k)>262144 then
    return 'HOLD_PUBLICATION'
  end
end
return redis.call('HGETALL',KEYS[2])
"""

MATCH_LOCK = """
MATCH (t:Task {id:$task_id})
SET t._rq_reservation_lock=true
REMOVE t._rq_reservation_lock
WITH t, datetime.realtime().epochMillis AS now
WHERE t.rq_generation=$generation AND t.execution_attempt=$generation
  AND t.rq_job_id=$job_id AND t.rq_intent_digest=$intent_digest
  AND t.rq_authority=$authority
  AND t.rq_publication_digest=$publication_digest
"""

CLAIM = (
    MATCH_LOCK
    + """
  AND t.status='RQ_PUBLISHED'
  AND t.claim_id IS NULL AND t.claimed_by IS NULL
  AND t.target_agent_id IS NULL
  AND coalesce(t.required_capabilities,t.capabilities,[])=['script']
  AND NOT EXISTS {
    MATCH (t)-[:HAS_ALLOCATION]->(a:AllocationReservation)
    WHERE a.status IN ['ACTIVE','CLAIMED']
  }
  AND NOT EXISTS {
    MATCH (t)-[:DISPATCHED_AS]->(d:Dispatch)
    WHERE d.paperclip_issue_id IS NOT NULL
  }
SET t.status='RQ_RUNNING',t.rq_worker=$worker,t.rq_claim_id=$claim_id,
    t.rq_lease_until_ts=now+$lease_ms,t.rq_claimed_at_ts=now,
    t.updated_at_ts=now
RETURN 'CLAIMED' AS disposition,t.status AS status
"""
)

RENEW = (
    MATCH_LOCK
    + """
  AND t.status='RQ_RUNNING' AND t.rq_worker=$worker
  AND t.rq_claim_id=$claim_id AND t.rq_lease_until_ts>now
SET t.rq_lease_until_ts=now+$lease_ms,t.updated_at_ts=now
RETURN 'RENEWED' AS disposition,t.status AS status
"""
)

EXPIRE = (
    MATCH_LOCK
    + """
  AND t.status='RQ_RUNNING' AND t.rq_lease_until_ts<=now
SET t.status='RQ_HOLD',t.rq_hold_reason='EXPIRED_EXECUTION_LEASE',
    t.updated_at_ts=now
RETURN 'HOLD' AS disposition,t.status AS status
"""
)


@dataclass(frozen=True)
class WorkerIdentity:
    reservation: ReservationIdentity
    publication_digest: str
    worker: str
    claim_id: str

    def parameters(self) -> dict[str, Any]:
        params = self.reservation.parameters()
        for value in (self.worker, self.claim_id):
            if (
                not isinstance(value, str)
                or re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value) is None
            ):
                raise ValueError("Invalid worker or claim identity")
        params.update(
            publication_digest=_digest(self.publication_digest),
            worker=self.worker,
            claim_id=self.claim_id,
        )
        return params


def _lease(lease_ms: int) -> int:
    if type(lease_ms) is not int or not 1000 <= lease_ms <= 900000:
        raise ValueError("Invalid worker lease")
    return lease_ms


def _publication_verified(queue: Any, params: dict[str, Any]) -> bool:
    try:
        # Read only: verify marker and job origin in one Redis observation.
        job_key = queue.job_class.key_for(params["job_id"])
        raw = queue.connection.eval(
            VERIFY_PUBLICATION,
            2,
            marker_key(params["job_id"]),
            job_key,
            params["publication_digest"],
            queue.name,
        )
        if not isinstance(raw, list) or len(raw) != 30:
            return False
        if not all(isinstance(v, bytes) for v in raw):
            return False
        fields = dict(zip(raw[::2], raw[1::2], strict=True))
        return (
            len(fields) == 15 and _digest_fields(fields) == params["publication_digest"]
        )
    except Exception:  # noqa: BLE001 -- uncertain Redis authority must fail closed
        return False


def claim(
    session: Any, queue: Any, identity: WorkerIdentity, *, lease_ms: int = 60000
) -> ReservationResult:
    """Grant execution ownership once, only after matching Redis and graph evidence.

    Even a replay of the same claim token is rejected. A lost response is
    ambiguous, not permission to execute. No automatic reassignment.
    """
    params = identity.parameters()
    params["lease_ms"] = _lease(lease_ms)
    if not _publication_verified(queue, params):
        return ReservationResult("HOLD_PUBLICATION", None)
    return _transition(session, CLAIM, params)


def renew(
    session: Any, identity: WorkerIdentity, *, lease_ms: int = 60000
) -> ReservationResult:
    """Renew an unexpired lease belonging to the exact worker and claim."""
    params = identity.parameters()
    params["lease_ms"] = _lease(lease_ms)
    return _transition(session, RENEW, params)


def expire(session: Any, identity: WorkerIdentity) -> ReservationResult:
    """Hold expired execution for reconciliation; never authorize a replacement."""
    return _transition(session, EXPIRE, identity.parameters())
