"""Read-only duplicate-delivery reconciliation, not execution authorization.

Only a trusted, deployment-bound caller may supply the reservation identity and
publication digest. A completed receipt can outlive its Redis job. No result
payload or original claim token is returned, and any non-positive lookup is HOLD.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from .rq_completion import CompletionResult, _result_json
from .rq_reservation import ReservationIdentity, _digest

LOOKUP = """
MATCH (t:Task {id:$task_id})
WHERE t.status='RQ_COMPLETED'
  AND t.execution_attempt=$generation AND t.rq_generation=$generation
  AND t.rq_job_id=$job_id AND t.rq_intent_digest=$intent_digest
  AND t.rq_authority=$authority AND t.rq_publication_digest=$publication_digest
  AND t.rq_completion_id=$receipt_id
MATCH (t)-[:HAS_RQ_COMPLETION]->(r:RQCompletionReceipt {id:$receipt_id})
WHERE r.task_id=$task_id AND r.generation=$generation AND r.job_id=$job_id
  AND r.intent_digest=$intent_digest AND r.authority=$authority
  AND r.publication_digest=$publication_digest
  AND r.worker=t.rq_worker AND r.claim_id=t.rq_claim_id
  AND r.outcome IN ['DONE','FAILED']
RETURN r.id AS receipt_id,r.result_digest AS result_digest,
       r.outcome AS outcome,r.completed_at_ts AS completed_at_ts,
       CASE WHEN size(r.result_json)<=65536 THEN r.result_json ELSE null END AS result_json
LIMIT 2
"""


def lookup_completion(
    session: Any, identity: ReservationIdentity, *, publication_digest: str
) -> CompletionResult:
    """Read a current-generation receipt; never claim, enqueue or execute.

    The digest is an identity binding, not authentication or proof of authority.
    A missing receipt cannot establish that an external effect never occurred.
    """
    params = identity.parameters()
    params.update(
        publication_digest=_digest(publication_digest),
        receipt_id="assistx-rq-completion-v1-"
        + hashlib.sha256(params["job_id"].encode("utf-8")).hexdigest(),
    )

    def tx_fn(tx: Any) -> CompletionResult:
        rows = list(tx.run(LOOKUP, params))
        if not rows:
            return CompletionResult("HOLD_NO_RECEIPT")
        if len(rows) != 1:
            return CompletionResult("HOLD_INVALID_RECEIPT")
        row = rows[0]
        payload = row["result_json"]
        if (
            not isinstance(payload, str)
            or len(payload.encode("utf-8")) > 65536
            or row["receipt_id"] != params["receipt_id"]
            or row["outcome"] not in {"DONE", "FAILED"}
            or type(row["completed_at_ts"]) is not int
            or row["completed_at_ts"] <= 0
        ):
            return CompletionResult("HOLD_INVALID_RECEIPT")
        try:
            if _result_json(json.loads(payload)) != payload:
                return CompletionResult("HOLD_INVALID_RECEIPT")
        except (ValueError, TypeError, RecursionError, OverflowError):
            return CompletionResult("HOLD_INVALID_RECEIPT")
        digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        if row["result_digest"] != digest:
            return CompletionResult("HOLD_INVALID_RECEIPT")
        return CompletionResult(
            "RECEIPT_FOUND",
            row["receipt_id"],
            digest,
            row["outcome"],
            row["completed_at_ts"],
        )

    try:
        return session.execute_read(tx_fn)
    except Exception:  # noqa: BLE001 -- uncertain graph read must fail closed
        return CompletionResult("HOLD_UNCERTAIN")
