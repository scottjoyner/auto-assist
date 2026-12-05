"""Claim-wide attempt census anchored to the existing monotonic witness.

Read-only: never revokes a grant, issues a receipt, releases a slot, or
dispatches work. An authorized controller must revoke the exact old grant
first. Revocation makes unconsumed reservations permanently non-executable.
Consumed reservations require independently verified terminal/no-effect
evidence and a complete resource-owner custody census.
"""
from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
import re

from .inference_attempt_ledger import ClaimGrant, AttemptDenied
from .inference_attempt_recovery import RecoverableWitnessedAttemptLedger
from .inference_attempt_witness import state_root

_SHA=re.compile(r"[0-9a-f]{64}")
_MAX_ATTEMPTS=100000


@dataclass(frozen=True)
class ClosedAttempt:
    request_key: str
    binding_sha256: str
    attempt: int
    consumed_at_ms: int | None


@dataclass(frozen=True)
class ClaimAttemptCensus:
    authority_id: str
    claim_key: str
    claim_binding: str
    attempts: tuple[ClosedAttempt,...]

    @property
    def document(self):
        return dict(schema="assistx-closed-claim-attempts.v1",authority_id=self.authority_id,
                    claim_key=self.claim_key,claim_binding=self.claim_binding,
                    attempts=[dict(request_key=x.request_key,binding_sha256=x.binding_sha256,
                        attempt=x.attempt,consumed_at_ms=x.consumed_at_ms) for x in self.attempts])

    @property
    def sha256(self):
        raw=json.dumps(self.document,sort_keys=True,separators=(",",":"),allow_nan=False).encode()
        return hashlib.sha256(raw).hexdigest()


def read_closed_claim_census(ledger,grant):
    """Verify exact local ledger state against a fresh signed witness twice.

    The read transaction holds the same SQLite lock used by reserve/consume.
    It performs no highwater update, witness advance or grant mutation.
    A permanent revocation plus unique grant key makes the claim-local
    census stable even when unrelated claims subsequently spend attempts.
    """
    if not isinstance(ledger,RecoverableWitnessedAttemptLedger) or not isinstance(grant,ClaimGrant):
        raise AttemptDenied("closed_claim_census_unavailable")
    try:
        with closing(ledger._connect()) as conn:
            before=ledger._fresh_statement()
            if before.root!=state_root(conn):
                raise ValueError()
            row=conn.execute("SELECT binding,maximum,spent,revoked FROM grants WHERE claim_key=?",
                             (grant.claim_key,)).fetchone()
            if (row is None or row[0]!=grant.binding or row[3]!=1
                    or type(row[1]) is not int or not 1<=row[1]<=_MAX_ATTEMPTS
                    or type(row[2]) is not int or not 0<=row[2]<=row[1]):
                raise ValueError()
            rows=conn.execute("""SELECT r.request_key,f.binding_digest,r.attempt,
                    f.consumed_at_ms,r.reserved_at_ms
                FROM reservations r LEFT JOIN dispatch_fences f ON f.request_key=r.request_key
                WHERE r.claim_key=? ORDER BY r.attempt LIMIT ?""",
                (grant.claim_key,_MAX_ATTEMPTS+1)).fetchall()
            if len(rows)!=row[2]:
                raise ValueError()
            attempts=[]
            for index,(key,binding,attempt,consumed,reserved) in enumerate(rows,1):
                # Legacy unbound reservations cannot be proven closed by this lane.
                if (not isinstance(key,str) or not _SHA.fullmatch(key)
                        or not isinstance(binding,str) or not _SHA.fullmatch(binding)
                        or type(attempt) is not int or attempt!=index
                        or type(reserved) is not int or reserved<=0
                        or (consumed is not None and
                            (type(consumed) is not int or consumed<reserved))):
                    raise ValueError()
                attempts.append(ClosedAttempt(key,binding,attempt,consumed))
            if len({a.request_key for a in attempts})!=len(attempts):
                raise ValueError()
            after=ledger._fresh_statement()
            if (before.generation,before.root)!=(after.generation,after.root):
                raise ValueError()
            return ClaimAttemptCensus(ledger.authority_id,grant.claim_key,grant.binding,tuple(attempts))
    except Exception:
        raise AttemptDenied("closed_claim_census_unavailable") from None


def verify_resolved_claim(*, ledger, grant, census_sha256, checkpoint_sha256,
                          verify_consumed, verify_claim_custody, verify_checkpoint):
    """Conjunctive check; no missing or truthy-but-not-True evidence is accepted.

    verify_consumed(census,attempt) must verify exact durable terminal evidence
    or a signed pre-effect refusal for each consumed reservation.
    verify_claim_custody(census) must cover every authorized resource owner,
    all occupied/expired slots, unresolved markers and in-flight effects.
    verify_checkpoint(census,checkpoint_sha256) must independently verify the
    durable recovery checkpoint. None may infer quiescence from timeout.
    """
    try:
        if (not isinstance(census_sha256,str) or not _SHA.fullmatch(census_sha256)
                or not isinstance(checkpoint_sha256,str) or not _SHA.fullmatch(checkpoint_sha256)
                or not all(callable(f) for f in (verify_consumed,verify_claim_custody,verify_checkpoint))):
            return False
        first=read_closed_claim_census(ledger,grant)
        if first.sha256!=census_sha256:
            return False
        for attempt in first.attempts:
            if attempt.consumed_at_ms is not None and verify_consumed(first,attempt) is not True:
                return False
        if (verify_claim_custody(first) is not True
                or verify_checkpoint(first,checkpoint_sha256) is not True):
            return False
        return read_closed_claim_census(ledger,grant)==first
    except Exception:
        return False


def reconcile_witnessed_terminals(census, checkpoints):
    """Exact-set recovery for the consumed subset of a permanently closed grant.

    checkpoints is an independently pinned list of ExactLoopCheckpoint
    instances. Missing, extra, repeated or mismatched evidence fails closed.
    A terminal checkpoint alone does not prove the runtime slot was released.
    Consumed attempts with pre-effect refusals require a separate path.
    """
    from .exact_loop_checkpoint import ExactLoopCheckpoint
    from .inference_attempt_ledger import _digest
    try:
        if (not isinstance(census,ClaimAttemptCensus)
                or not isinstance(checkpoints,(list,tuple))
                or len(checkpoints)>_MAX_ATTEMPTS):
            raise ValueError()
        expected={a.request_key:a for a in census.attempts if a.consumed_at_ms is not None}
        if len(expected)!=len(checkpoints):
            raise ValueError()
        observed={}
        scopes=set()
        executions=set()
        for cp in checkpoints:
            if not isinstance(cp,ExactLoopCheckpoint):
                raise ValueError()
            row=cp.recover_terminal_metadata()
            key=_digest("request/v1",row["request_id"])
            attempt=expected.get(key)
            scope=json.dumps(cp.witness.identity(),sort_keys=True,separators=(",",":"))
            if (key in observed or scope in scopes or row["execution_id"] in executions
                    or attempt is None or row["attempt"]!=attempt.attempt
                    or row["binding_sha256"]!=attempt.binding_sha256
                    or row["persisted_at_ms"]<attempt.consumed_at_ms):
                raise ValueError()
            scopes.add(scope)
            executions.add(row["execution_id"])
            observed[key]=row
        if set(observed)!=set(expected):
            raise ValueError()
        return tuple(observed[k] for k in sorted(observed))
    except Exception:
        raise AttemptDenied("closed_claim_terminal_evidence_unavailable") from None
