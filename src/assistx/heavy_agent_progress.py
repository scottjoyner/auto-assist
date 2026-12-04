"""Bounded coordinator connecting approved actions, durable attempts and completion.

No production transport or authority. The caller provisions an exclusive journal,
an independently authorized action registry, and authenticated executor/evidence
adapters. Model output can select an existing action ID, never define its effect.
"""
from dataclasses import dataclass
import hashlib
import json
import re
import time
from .heavy_agent_recovery import Outcome, RecoveryRejected
from .heavy_agent_task_contract import evaluate
from .lfm3_agent_canary import parse_json
from .heavy_agent_escalation import EscalationHold

@dataclass(frozen=True)
class Action:
    action_id: str
    requirement_id: str
    effect: str
    description: str

def _fingerprint(contract,action):
    return hashlib.sha256(json.dumps([contract.fingerprint,action.requirement_id,
        action.action_id,action.effect],separators=(",",":")).encode()).hexdigest()

def run(journal, actions, choose, execute, observe, *, max_decisions=24,
        max_idle=3, seconds=300):
    """Return verified only after durable progress AND a fresh completion gate.

    The chooser sees only the original contract and approved IDs; its claims of
    success are ignored. Execute/observe must authenticate their own receipts.
    The deadline is cooperative; adapters must enforce real transport deadlines.
    """
    if (type(max_decisions) is not int or not 1<=max_decisions<=192
        or type(max_idle) is not int or not 1<=max_idle<=8
        or type(seconds) is not int or not 1<=seconds<=1800):
        raise ValueError("invalid progress budget")
    contract=journal.contract
    reqs={r.requirement_id:r for r in contract.requirements}
    catalog={}
    for a in actions:
        if (not isinstance(a,Action) or not isinstance(a.action_id,str)
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}",a.action_id)
            or a.action_id in catalog or a.requirement_id not in reqs
            or a.effect!=reqs[a.requirement_id].kind
            or a.effect in contract.forbidden_effects
            or not isinstance(a.description,str) or not a.description.strip()
            or len(a.description)>512):
            raise ValueError("invalid approved action")
        catalog[a.action_id]=a
    if len(catalog)>192: raise ValueError("action registry too large")
    deadline=time.monotonic()+seconds
    idle=0
    decisions=0
    rejected=0
    reason="decision_budget"
    while decisions<max_decisions:
        if time.monotonic()>=deadline:
            reason="deadline";break
        state=journal.snapshot()
        if state["status"]=="ready_for_completion_gate":
            reason="completion_gate";break
        ready=set(state["ready"])
        if not ready:
            reason="reconciliation_or_dependencies";break
        options={k:a for k,a in catalog.items() if a.requirement_id in ready}
        if not options:
            reason="no_approved_action";break
        decisions+=1
        try:
            proposal=parse_json(choose({"request":contract.request,
                "contract_sha256":contract.fingerprint,"states":state["states"],
                "actions":{k:{"requirement_id":a.requirement_id,"description":a.description}
                           for k,a in options.items()}},deadline))
            if set(proposal)!={"action"} or not isinstance(proposal["action"],str):
                raise ValueError("invalid choice")
            a=options[proposal["action"]]
            if time.monotonic()>=deadline:
                reason="deadline";break
            attempt=journal.begin(a.requirement_id,_fingerprint(contract,a))
        except EscalationHold:
            reason="model_escalation_hold";break
        except Exception:
            rejected+=1
            idle+=1
            if idle>=max_idle:
                reason="no_productive_action";break
            continue
        try:
            outcome=execute(a,attempt,deadline)
            if not isinstance(outcome,Outcome) or outcome.attempt!=attempt:
                raise ValueError("invalid executor outcome")
            journal.record(outcome)
        except Exception:
            # No fabricated receipt and no automatic retry of an unknown effect.
            journal.interrupt(attempt)
            reason="execution_requires_reconciliation";break
        updated=journal.snapshot()
        if updated["states"][a.requirement_id]=="reconcile":
            reason="execution_requires_reconciliation";break
        if updated["states"][a.requirement_id]=="verified":
            idle=0
        else:
            idle+=1
            if idle>=max_idle:
                reason="no_verified_progress";break
    state=journal.snapshot()
    gate=None
    if state["status"]=="ready_for_completion_gate" and time.monotonic()<deadline:
        try:
            observations,audit=observe(contract,deadline)
            gate=evaluate(contract,observations,audit=audit)
            if time.monotonic()>=deadline:
                reason="deadline"
            else:
                reason="verified" if gate["status"]=="verified" else "completion_evidence_failed"
        except Exception:
            reason="completion_evidence_unavailable"
    return {"contract_sha256":contract.fingerprint,
        "status":"verified" if reason=="verified" else "hold",
        "reason":reason,"decisions":decisions,"rejected_proposals":rejected,
        "ledger":state,"completion_gate":gate,"admission_granted":False}
