"""Read-only routing candidates for the exact-extraction queue.

Never changes queue state, claims a task, or produces inference receipts.
A deterministic candidate is still subject to independent acceptance.
"""
from __future__ import annotations

import hashlib
import json
import re

from .exact_extraction_triage import classify_exact_extraction

_FIELDS = {"id", "source_file", "source_revision", "source", "source_sha256",
           "question", "expected"}
_STATES = {"accepted", "rejected", "queued", "running", "uncertain"}


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def plan_exact_extraction(manifest, queue_rows):
    """Plan only when the complete manifest and queue snapshot agree.

    The caller must acquire a shared queue lock when collecting the snapshot.
    No result authorizes execution or establishes a physical model completion.
    """
    if (type(manifest) is not list or type(queue_rows) is not list
            or not 0 < len(manifest) <= 4096
            or len(manifest) != len(queue_rows)):
        raise ValueError("invalid queue snapshot")
    indexed = {}
    for job in manifest:
        if (type(job) is not dict or set(job) != _FIELDS
                or not all(type(v) is str for v in job.values())
                or not re.fullmatch(r"[0-9a-f]{40}", job["source_revision"])
                or not 0 < len(job["source"]) <= 65536
                or not 0 < len(job["question"]) <= 512
                or not 0 < len(job["expected"]) <= 512):
            raise ValueError("invalid job")
        try:
            identity = _sha(json.dumps({k:v for k,v in job.items() if k != "id"},
                                        sort_keys=True).encode())
            digest = _sha(job["source"].encode())
        except UnicodeError:
            raise ValueError("invalid job encoding") from None
        if (identity != job["id"] or digest != job["source_sha256"]
                or identity in indexed):
            raise ValueError("invalid or duplicate job identity")
        indexed[identity] = job
    states = {}
    for row in queue_rows:
        if type(row) is not dict or set(row) != {"id", "payload", "state", "has_receipt"}:
            raise ValueError("invalid queue row")
        jid, state = row["id"], row["state"]
        if (type(jid) is not str or jid not in indexed or jid in states
                or row["payload"] != indexed[jid]
                or type(state) is not str or state not in _STATES
                or type(row["has_receipt"]) is not bool
                or row["has_receipt"] != (state != "queued")):
            raise ValueError("queue identity or state mismatch")
        states[jid] = state
    if set(states) != set(indexed):
        raise ValueError("incomplete queue")
    hold = any(s in {"running", "uncertain"} for s in states.values())
    decisions = []
    for jid, job in indexed.items():
        if states[jid] != "queued":
            continue
        candidate = None if hold else classify_exact_extraction(job["question"], job["source"])
        decision = {"job_id": jid, "source_revision":job["source_revision"],
                    "source_sha256":job["source_sha256"],
                    "route": "hold" if hold else "deterministic_candidate" if candidate else "model_review"}
        if candidate:
            decision.update(method=candidate.method, value=candidate.value,
                            question_sha256=candidate.question_sha256)
        decisions.append(decision)
    return {"schema": "assistx.exact-extraction-plan.v1", "hold": hold,
            "decisions": decisions, "production_claim": False,
            "production_admission": False, "inference_performed": False,
            "queue_modified": False}
