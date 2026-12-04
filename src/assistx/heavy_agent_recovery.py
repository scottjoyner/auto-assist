"""Non-admitting dependency and recovery policy for heavy-agent tasks.

Single coordinator owns the in-memory ledger. Only trusted adapters may
record outcomes; model proposals never attest execution or authorize effects.
Persistence, cross-process locks and production transport are separate gates.
"""
from dataclasses import dataclass
from threading import RLock
from uuid import uuid4
import re
from .heavy_agent_task_contract import Contract

class RecoveryRejected(ValueError):
    pass

@dataclass(frozen=True)
class Step:
    requirement_id: str
    dependencies: tuple[str,...] = ()
    max_attempts: int = 3

@dataclass(frozen=True)
class Attempt:
    attempt_id: str
    contract_sha256: str
    requirement_id: str
    action_sha256: str

@dataclass(frozen=True)
class Outcome:
    attempt: Attempt
    receipt_id: str
    state: str  # verified, failed_no_effect, failed_effect_known, ambiguous
    effect_reconciled: bool = False

class RecoveryLedger:
    def __init__(self, contract: Contract, steps, *, max_parallel=4, max_total_attempts=64):
        steps=tuple(steps)
        ids={r.requirement_id for r in contract.requirements}
        if (not steps or any(not isinstance(s,Step) for s in steps)
            or {s.requirement_id for s in steps}!=ids or len(steps)!=len(ids)
            or type(max_parallel) is not int or not 1<=max_parallel<=4
            or type(max_total_attempts) is not int or not 1<=max_total_attempts<=192):
            raise RecoveryRejected("invalid plan")
        self.contract=contract
        self.steps={s.requirement_id:s for s in steps}
        self.requirements={r.requirement_id:r for r in contract.requirements}
        for s in steps:
            if (not isinstance(s.dependencies,tuple) or len(set(s.dependencies))!=len(s.dependencies)
                or not set(s.dependencies)<=ids or s.requirement_id in s.dependencies
                or type(s.max_attempts) is not int or not 1<=s.max_attempts<=3):
                raise RecoveryRejected("invalid dependency or budget")
        pending=set(ids)
        while pending:
            roots={i for i in pending if not set(self.steps[i].dependencies)&pending}
            if not roots: raise RecoveryRejected("dependency cycle")
            pending-=roots
        self.max_parallel=max_parallel
        self.max_total_attempts=max_total_attempts
        self._states={i:"pending" for i in ids}
        self._actions={i:set() for i in ids}
        self._active={}
        self._unresolved={}
        self._receipts=set()
        self._attempts=0
        self._lock=RLock()

    def _conflicts(self,i,j):
        a,b=self.requirements[i],self.requirements[j]
        return a.target==b.target and "change" in {a.kind,b.kind}

    def ready(self):
        with self._lock:
            if len(self._active)>=self.max_parallel or self._attempts>=self.max_total_attempts:
                return ()
            return tuple(sorted(i for i,s in self.steps.items()
                if self._states[i] in {"pending","retry"}
                and len(self._actions[i])<s.max_attempts
                and all(self._states[d]=="verified" for d in s.dependencies)
                and not any(self._conflicts(i,j) for j in self._active)
                and not any(self._conflicts(i,j) for j,state in self._states.items()
                            if state=="reconcile")))

    def begin(self, requirement_id, action_sha256, *, _attempt_id=None):
        """Reserve a logical attempt, not permission to invoke a tool."""
        with self._lock:
            if requirement_id not in self.ready():
                raise RecoveryRejected("not ready")
            if (not isinstance(action_sha256,str) or not re.fullmatch(r"[0-9a-f]{64}",action_sha256)
                or action_sha256 in self._actions[requirement_id]):
                raise RecoveryRejected("invalid or repeated action")
            attempt_id=uuid4().hex if _attempt_id is None else _attempt_id
            if not isinstance(attempt_id,str) or not re.fullmatch(r"[0-9a-f]{32}",attempt_id):
                raise RecoveryRejected("invalid attempt identity")
            a=Attempt(attempt_id,self.contract.fingerprint,requirement_id,action_sha256)
            self._actions[requirement_id].add(action_sha256)
            self._active[requirement_id]=a
            self._states[requirement_id]="running"
            self._attempts+=1
            return a

    def record(self, outcome: Outcome):
        with self._lock:
            if not isinstance(outcome,Outcome) or not isinstance(outcome.attempt,Attempt):
                raise RecoveryRejected("trusted outcome required")
            i=outcome.attempt.requirement_id
            if (self._active.get(i)!=outcome.attempt
                or not isinstance(outcome.receipt_id,str) or not outcome.receipt_id.strip()
                or len(outcome.receipt_id)>160 or outcome.receipt_id in self._receipts
                or outcome.state not in {"verified","failed_no_effect","failed_effect_known","ambiguous"}):
                raise RecoveryRejected("invalid or replayed outcome")
            self._receipts.add(outcome.receipt_id)
            del self._active[i]
            if outcome.state=="verified" and outcome.effect_reconciled is True:
                self._states[i]="verified"
            elif outcome.state=="ambiguous" or outcome.effect_reconciled is not True:
                self._states[i]="reconcile"
                self._unresolved[i]=outcome.attempt
            elif len(self._actions[i])>=self.steps[i].max_attempts:
                self._states[i]="exhausted"
            else:
                self._states[i]="retry"
            return self._states[i]

    def interrupt(self, attempt):
        """Fence a locally interrupted dispatch without inventing an executor receipt."""
        with self._lock:
            i=attempt.requirement_id
            if self._active.get(i)!=attempt:
                raise RecoveryRejected("unknown active attempt")
            del self._active[i]
            self._unresolved[i]=attempt
            self._states[i]="reconcile"

    def reconcile(self, outcome):
        """Accept only an independently reconciled outcome for the exact attempt."""
        with self._lock:
            if not isinstance(outcome,Outcome) or not isinstance(outcome.attempt,Attempt):
                raise RecoveryRejected("trusted outcome required")
            i=outcome.attempt.requirement_id
            if (self._unresolved.get(i)!=outcome.attempt
                or outcome.effect_reconciled is not True
                or outcome.state not in {"verified","failed_no_effect","failed_effect_known"}
                or not isinstance(outcome.receipt_id,str) or not outcome.receipt_id.strip()
                or len(outcome.receipt_id)>160 or outcome.receipt_id in self._receipts):
                raise RecoveryRejected("invalid reconciliation")
            self._receipts.add(outcome.receipt_id)
            del self._unresolved[i]
            self._states[i]=("verified" if outcome.state=="verified" else
                "exhausted" if len(self._actions[i])>=self.steps[i].max_attempts else "retry")
            return self._states[i]

    def snapshot(self):
        with self._lock:
            return {"contract_sha256":self.contract.fingerprint,
                    "states":dict(sorted(self._states.items())),
                    "attempts":self._attempts,"ready":self.ready(),
                    "status":"ready_for_completion_gate" if all(
                        s=="verified" for s in self._states.values()) else "incomplete",
                    "admission_granted":False}
