"""Completion gates for explicitly authorized task requirements.

This is a non-admitting policy primitive. The trusted caller must compile and
approve the requirements, and supply independently authenticated observations.
A model response or a model-provided receipt is never an observation.
"""
from dataclasses import dataclass, asdict
import hashlib
import json
import re
import time

ID = re.compile(r"[a-zA-Z0-9_.:/-]{1,160}")
KINDS = frozenset({"read","change","test","artifact","answer"})
STATES = frozenset({"pass","fail","unavailable"})

def _digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(",",":"),
                            ensure_ascii=False,allow_nan=False).encode()).hexdigest()

def _valid_id(value):
    return isinstance(value,str) and ID.fullmatch(value) is not None

@dataclass(frozen=True)
class Requirement:
    requirement_id: str
    kind: str
    target: str
    check_id: str
    expected: str

@dataclass(frozen=True)
class Contract:
    request: str
    requirements: tuple[Requirement,...]
    forbidden_effects: tuple[str,...] = ()
    max_age_ms: int = 300000

    def __post_init__(self):
        if (not isinstance(self.request,str) or not self.request.strip()
            or len(self.request.encode())>8*1024*1024
            or not isinstance(self.requirements,tuple) or not 1<=len(self.requirements)<=64
            or not isinstance(self.forbidden_effects,tuple)
            or any(not _valid_id(x) for x in self.forbidden_effects)
            or type(self.max_age_ms) is not int or not 1000<=self.max_age_ms<=3600000):
            raise ValueError("invalid contract")
        for r in self.requirements:
            if (not isinstance(r,Requirement) or not _valid_id(r.requirement_id)
                or r.kind not in KINDS or not _valid_id(r.target)
                or not _valid_id(r.check_id) or not isinstance(r.expected,str)
                or not r.expected.strip() or len(r.expected.encode())>4096):
                raise ValueError("invalid requirement")
        if len({r.requirement_id for r in self.requirements})!=len(self.requirements):
            raise ValueError("duplicate requirement")
        if len(set(self.forbidden_effects))!=len(self.forbidden_effects):
            raise ValueError("duplicate restriction")

    @property
    def fingerprint(self):
        return _digest(asdict(self))

@dataclass(frozen=True)
class Observation:
    contract_sha256: str
    requirement_id: str
    target: str
    check_id: str
    receipt_id: str
    observed_at_ms: int
    state: str
    observed: str

@dataclass(frozen=True)
class EffectAudit:
    contract_sha256: str
    receipt_id: str
    observed_at_ms: int
    effects: tuple[str,...]
    coverage_complete: bool

def evaluate(contract, observations, *, audit=None, now_ms=None):
    """Fail closed on ambiguity; compare exact expected and observed values.

    Authenticity must already be enforced by the observation adapter. Evidence
    is scoped to one contract and requirement. Never feed model-generated JSON
    into this interface as trusted observations.
    """
    now=int(time.time()*1000) if now_ms is None else now_ms
    if type(now) is not int or now<0:
        raise ValueError("invalid clock")
    digest=contract.fingerprint
    by_id={r.requirement_id:r for r in contract.requirements}
    collected={}
    anomalies=[]
    used=set()
    def fresh(t):
        return type(t) is int and 0<=now-t<=contract.max_age_ms
    for o in observations:
        if (not isinstance(o,Observation) or o.contract_sha256!=digest
            or o.requirement_id not in by_id or not _valid_id(o.receipt_id)
            or o.state not in STATES or not isinstance(o.observed,str)
            or not fresh(o.observed_at_ms)):
            anomalies.append("invalid_or_stale_observation")
            continue
        r=by_id[o.requirement_id]
        if o.target!=r.target or o.check_id!=r.check_id:
            anomalies.append("wrong_target_or_check")
            continue
        if o.receipt_id in used or r.requirement_id in collected:
            anomalies.append("duplicate_or_conflicting_observation")
            continue
        used.add(o.receipt_id)
        collected[r.requirement_id]=o
    rows=[]
    for r in contract.requirements:
        o=collected.get(r.requirement_id)
        status=("missing" if o is None else "unavailable" if o.state=="unavailable"
                else "verified" if o.state=="pass" and o.observed==r.expected else "failed")
        rows.append({"requirement_id":r.requirement_id,"kind":r.kind,"target":r.target,
                     "status":status,"receipt_id":o.receipt_id if o else None})
    if contract.forbidden_effects:
        if (not isinstance(audit,EffectAudit) or audit.contract_sha256!=digest
            or not _valid_id(audit.receipt_id) or audit.receipt_id in used
            or not fresh(audit.observed_at_ms) or audit.coverage_complete is not True
            or not isinstance(audit.effects,tuple) or any(not _valid_id(e) for e in audit.effects)):
            anomalies.append("effect_audit_missing_or_incomplete")
        elif set(audit.effects)&set(contract.forbidden_effects):
            anomalies.append("forbidden_effect_observed")
    complete=not anomalies and all(r["status"]=="verified" for r in rows)
    return {"contract_sha256":digest,"status":"verified" if complete else "hold",
            "requirements":rows,"anomalies":anomalies,
            "verified_count":sum(r["status"]=="verified" for r in rows),
            "required_count":len(rows),"admission_granted":False}
