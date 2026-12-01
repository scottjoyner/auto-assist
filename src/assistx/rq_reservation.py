"""Proposed canonical RQ reservation, not wired into production execution.

Requires a unique Task.id constraint, verified canonical graph authority and
explicit migration/compatibility review of RQ_RESERVED/RQ_PUBLISHED/RQ_HOLD.
No worker execution or external side effects are authorized by this module.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from .rq_publication import publication_job_id

RESERVE = """
MATCH (t:Task {id:$task_id})
SET t._rq_reservation_lock=true
REMOVE t._rq_reservation_lock
WITH t
CALL {
  WITH t
  WITH t
  WHERE t.status IN ['RQ_RESERVED','RQ_PUBLISHED','RQ_HOLD']
    AND t.rq_generation=$generation AND t.rq_job_id=$job_id
    AND t.rq_intent_digest=$intent_digest AND t.rq_authority=$authority
    AND t.execution_attempt=$generation
  RETURN CASE WHEN t.status='RQ_HOLD' THEN 'HOLD' ELSE 'REPLAY' END AS disposition
  UNION
  WITH t
  WITH t
  WHERE t.status='READY' AND coalesce(t.execution_attempt,0)=$generation-1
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
  SET t.status='RQ_RESERVED', t.execution_attempt=$generation,
      t.rq_generation=$generation,t.rq_job_id=$job_id,
      t.rq_intent_digest=$intent_digest,t.rq_authority=$authority,
      t.rq_reserved_at_ts=timestamp(),t.updated_at_ts=timestamp()
  REMOVE t.rq_publication_digest,t.rq_hold_reason
  RETURN 'RESERVED' AS disposition
}
RETURN disposition,t.status AS status
"""

ACK = """
MATCH (t:Task {id:$task_id})
SET t._rq_reservation_lock=true
REMOVE t._rq_reservation_lock
WITH t
WHERE t.rq_generation=$generation AND t.execution_attempt=$generation
  AND t.rq_job_id=$job_id AND t.rq_intent_digest=$intent_digest
  AND t.rq_authority=$authority
  AND (t.status='RQ_RESERVED' OR
    (t.status='RQ_PUBLISHED' AND t.rq_publication_digest=$publication_digest))
SET t.status='RQ_PUBLISHED',t.rq_publication_digest=$publication_digest,
    t.rq_published_at_ts=coalesce(t.rq_published_at_ts,timestamp()),
    t.updated_at_ts=timestamp()
RETURN 'ACKNOWLEDGED' AS disposition,t.status AS status
"""

HOLD = """
MATCH (t:Task {id:$task_id})
SET t._rq_reservation_lock=true
REMOVE t._rq_reservation_lock
WITH t
WHERE t.rq_generation=$generation AND t.execution_attempt=$generation
  AND t.rq_job_id=$job_id AND t.rq_intent_digest=$intent_digest
  AND t.rq_authority=$authority
  AND t.status IN ['RQ_RESERVED','RQ_PUBLISHED','RQ_HOLD']
SET t.status='RQ_HOLD',t.rq_hold_reason=coalesce(t.rq_hold_reason,$reason),
    t.updated_at_ts=timestamp()
RETURN 'HOLD' AS disposition,t.status AS status
"""


def _digest(value: str) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise ValueError("Expected lowercase SHA-256 digest")
    return value


@dataclass(frozen=True)
class ReservationIdentity:
    task_id: str
    generation: int
    intent_digest: str
    authority: str

    def parameters(self) -> dict[str, Any]:
        job_id = publication_job_id(self.task_id, self.generation)
        if (
            not isinstance(self.authority, str)
            or re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", self.authority) is None
        ):
            raise ValueError("Invalid authority identity")
        return {
            "task_id": self.task_id,
            "generation": self.generation,
            "job_id": job_id,
            "intent_digest": _digest(self.intent_digest),
            "authority": self.authority,
        }


@dataclass(frozen=True)
class ReservationResult:
    disposition: str
    status: str | None


def _transition(session: Any, query: str, params: dict[str, Any]) -> ReservationResult:
    def tx_fn(tx: Any) -> ReservationResult:
        rows = list(tx.run(query, params))
        if not rows:
            return ReservationResult("REJECTED", None)
        if len(rows) != 1:
            # Roll back all writes if the assumed unique Task identity is violated.
            raise RuntimeError("Ambiguous canonical task identity")
        return ReservationResult(rows[0]["disposition"], rows[0]["status"])

    try:
        return session.execute_write(tx_fn)
    except Exception:  # noqa: BLE001 -- uncertain graph transaction must fail closed
        return ReservationResult("HOLD_UNCERTAIN", None)


def reserve(session: Any, identity: ReservationIdentity) -> ReservationResult:
    """Reserve exactly one task generation; never submit an RQ job."""
    return _transition(session, RESERVE, identity.parameters())


def acknowledge(
    session: Any,
    identity: ReservationIdentity,
    *,
    publication_digest: str,
    disposition: str,
) -> ReservationResult:
    """Record independently verified publication evidence, not worker delivery.

    Caller must verify the actual marker in the authorized Redis namespace.
    A mere string supplied by an untrusted client is not evidence.
    """
    params = identity.parameters()
    if disposition not in {"PUBLISHED", "REPLAY"}:
        return ReservationResult("REJECTED", None)
    params["publication_digest"] = _digest(publication_digest)
    return _transition(session, ACK, params)


def hold(
    session: Any, identity: ReservationIdentity, *, reason: str
) -> ReservationResult:
    """Persist an ambiguous publication HOLD; never release or retry execution."""
    params = identity.parameters()
    if reason not in {
        "HOLD_PREPARED",
        "HOLD_UNCERTAIN",
        "HOLD_MISSING_JOB",
        "CONFLICT",
    }:
        raise ValueError("Unrecognized hold reason")
    params["reason"] = reason
    return _transition(session, HOLD, params)
