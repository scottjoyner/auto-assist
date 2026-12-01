"""Review-only completion receipt for the canonical RQ ownership candidate.

No execution or external effects here. Requires verified graph authority,
unique Task.id, and a unique RQCompletionReceipt.id constraint before wiring.
Receipts are separate graph nodes, never overwritten by a later generation.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from .rq_ownership import MATCH_LOCK, WorkerIdentity

COMPLETE = (
    MATCH_LOCK
    + """
  AND t.status='RQ_RUNNING'
    AND t.rq_worker=$worker AND t.rq_claim_id=$claim_id
    AND t.rq_lease_until_ts>now
    AND NOT EXISTS { MATCH (:RQCompletionReceipt {id:$receipt_id}) }
    AND t.claim_id IS NULL AND t.claimed_by IS NULL
    AND t.target_agent_id IS NULL
    AND NOT EXISTS {
      MATCH (t)-[:HAS_ALLOCATION]->(a:AllocationReservation)
      WHERE a.status IN ['ACTIVE','CLAIMED']
    }
    AND NOT EXISTS {
      MATCH (t)-[:DISPATCHED_AS]->(d:Dispatch)
      WHERE d.paperclip_issue_id IS NOT NULL
    }
  CREATE (r:RQCompletionReceipt {id:$receipt_id,task_id:$task_id,
      generation:$generation,job_id:$job_id,intent_digest:$intent_digest,
      authority:$authority,publication_digest:$publication_digest,
      worker:$worker,claim_id:$claim_id,outcome:$outcome,
      result_json:$result_json,result_digest:$result_digest,completed_at_ts:now})
  CREATE (t)-[:HAS_RQ_COMPLETION]->(r)
  SET t.status='RQ_COMPLETED',t.rq_completion_id=r.id,t.updated_at_ts=now
RETURN 'COMPLETED' AS disposition,r.id AS receipt_id,r.result_digest AS result_digest,
       r.outcome AS outcome,r.completed_at_ts AS completed_at_ts
"""
)

REPLAY = (
    MATCH_LOCK
    + """
  AND t.status='RQ_COMPLETED' AND t.rq_completion_id=$receipt_id
    AND t.rq_worker=$worker AND t.rq_claim_id=$claim_id
  MATCH (t)-[:HAS_RQ_COMPLETION]->(r:RQCompletionReceipt {id:$receipt_id})
  WHERE r.task_id=$task_id AND r.generation=$generation AND r.job_id=$job_id
    AND r.intent_digest=$intent_digest AND r.authority=$authority
    AND r.publication_digest=$publication_digest AND r.worker=$worker
    AND r.claim_id=$claim_id AND r.outcome=$outcome
    AND r.result_digest=$result_digest AND r.result_json=$result_json
RETURN 'REPLAY' AS disposition,r.id AS receipt_id,r.result_digest AS result_digest,
       r.outcome AS outcome,r.completed_at_ts AS completed_at_ts
"""
)


@dataclass(frozen=True)
class CompletionResult:
    disposition: str
    receipt_id: str | None = None
    result_digest: str | None = None
    outcome: str | None = None
    completed_at_ts: int | None = None


def _result_json(result: Any) -> str:
    # Only JSON data. Bound the persisted receipt; never store arbitrary traces.
    def valid(value: Any, depth: int = 0) -> bool:
        if depth > 16:
            return False
        if value is None or type(value) in (str, bool, int, float):
            return True
        if isinstance(value, list):
            return len(value) <= 1024 and all(valid(x, depth + 1) for x in value)
        if isinstance(value, dict):
            return len(value) <= 1024 and all(
                isinstance(k, str) and valid(v, depth + 1) for k, v in value.items()
            )
        return False

    if not valid(result):
        raise ValueError("Unsupported completion result")
    encoded = json.dumps(
        result,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )
    if len(encoded.encode("utf-8")) > 65536:
        raise ValueError("Completion result exceeds receipt bound")
    return encoded


def complete(
    session: Any, identity: WorkerIdentity, *, outcome: str, result: Any
) -> CompletionResult:
    """Commit a fenced receipt or replay the exact previously committed receipt.

    Call only after authorized execution. External effects are not transactional
    with this graph write. Lost replies are ambiguous until exact replay.
    """
    params = identity.parameters()
    if outcome not in {"DONE", "FAILED"}:
        raise ValueError("Unsupported completion outcome")
    payload = _result_json(result)
    params.update(
        receipt_id="assistx-rq-completion-v1-"
        + hashlib.sha256(params["job_id"].encode("utf-8")).hexdigest(),
        outcome=outcome,
        result_json=payload,
        result_digest=hashlib.sha256(payload.encode("utf-8")).hexdigest(),
    )

    def tx_fn(tx: Any) -> CompletionResult:
        rows = list(tx.run(COMPLETE, params))
        if not rows:
            rows = list(tx.run(REPLAY, params))
        if not rows:
            return CompletionResult("REJECTED")
        if len(rows) != 1:
            raise RuntimeError("Ambiguous completion receipt")
        row = rows[0]
        if (
            row["disposition"] not in {"COMPLETED", "REPLAY"}
            or row["receipt_id"] != params["receipt_id"]
            or row["result_digest"] != params["result_digest"]
            or row["outcome"] != outcome
            or type(row["completed_at_ts"]) is not int
        ):
            raise RuntimeError("Invalid completion receipt")
        return CompletionResult(
            row["disposition"],
            row["receipt_id"],
            row["result_digest"],
            row["outcome"],
            row["completed_at_ts"],
        )

    try:
        return session.execute_write(tx_fn)
    except Exception:  # noqa: BLE001 -- ambiguous graph commit must fail closed
        return CompletionResult("HOLD_UNCERTAIN")
