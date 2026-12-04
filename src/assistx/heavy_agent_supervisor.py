"""Non-admitting heavy-agent supervisor.

Trusted callers supply tasks and a qualified profile; an owner-mediated broker
must enforce leases, deadlines, exact runtime identity and physical slot custody.
This module never opens endpoints or grants execution authority.
"""
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Callable

from .heavy_agent_capacity import select_profiles


class PlanRejected(ValueError):
    pass

@dataclass(frozen=True)
class Work:
    task_id: str
    role: str
    prompt: str
    output_tokens: int

@dataclass(frozen=True)
class Completion:
    task_id: str
    profile_id: str
    model: str
    answer: str
    prompt_tokens: int
    completion_tokens: int
    terminal: bool
    finish_reason: str
    slot_receipt: str
    reasoning_tokens: int = 0

@dataclass(frozen=True)
class BrokerPreDispatchReceipt:
    """Broker-issued evidence that an invocation stopped before upstream dispatch."""
    task_id: str
    profile_id: str
    model_artifact_fingerprint: str
    runtime_instance_id: str
    generation: int
    receipt_id: str
    reason: str
    request_sent: bool = False
    attempt_id: str | None = None
    request_sha256: str | None = None
    plan_sha256: str | None = None
    refusal_certificate: dict | None = None

    def __post_init__(self):
        if (not isinstance(self.task_id,str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}",self.task_id)
            or not isinstance(self.profile_id,str) or not self.profile_id or len(self.profile_id)>128
            or not isinstance(self.model_artifact_fingerprint,str)
            or not re.fullmatch(r"sha256:[0-9a-f]{64}",self.model_artifact_fingerprint)
            or not isinstance(self.runtime_instance_id,str) or not self.runtime_instance_id
            or len(self.runtime_instance_id)>256 or type(self.generation) is not int or self.generation<1
            or not isinstance(self.receipt_id,str)
            or not re.fullmatch(r"[A-Za-z0-9_.:-]{16,256}",self.receipt_id)
            or not isinstance(self.reason,str) or not self.reason or len(self.reason)>128
            or self.request_sent is not False
            or self.attempt_id is not None and not re.fullmatch(r"[0-9a-f]{32}",self.attempt_id)
            or self.request_sha256 is not None and not re.fullmatch(r"[0-9a-f]{64}",self.request_sha256)
            or self.plan_sha256 is not None and not re.fullmatch(r"[0-9a-f]{64}",self.plan_sha256)
            or self.refusal_certificate is not None and (
                not isinstance(self.refusal_certificate,dict)
                or set(self.refusal_certificate)!={"body","signature"}
                or not isinstance(self.refusal_certificate.get("body"),dict)
                or not isinstance(self.refusal_certificate.get("signature"),str)
                or self.attempt_id is None or self.request_sha256 is None or self.plan_sha256 is None)):
            raise ValueError("invalid broker pre-dispatch receipt")

@dataclass(frozen=True)
class Planned:
    work: Work
    prompt_tokens: int

@dataclass(frozen=True)
class BrokerAttempt(Planned):
    """Attempt identity propagated unchanged to the owner-mediated broker."""
    attempt_id: str
    request_sha256: str
    plan_sha256: str
    prompt_sha256: str
    token_sequence_sha256: str

    def __post_init__(self):
        if (not re.fullmatch(r"[0-9a-f]{32}",self.attempt_id)
            or not re.fullmatch(r"[0-9a-f]{64}",self.request_sha256)
            or not re.fullmatch(r"[0-9a-f]{64}",self.plan_sha256)
            or not re.fullmatch(r"[0-9a-f]{64}",self.prompt_sha256)
            or not re.fullmatch(r"[0-9a-f]{64}",self.token_sequence_sha256)):
            raise ValueError("invalid broker attempt identity")

def prepare(work, profiles, count_tokens: Callable, *, parallel, vram_bytes,
            reserve_bytes, context_reserve=1024):
    """Count complete rendered prompts with each candidate's actual tokenizer."""
    work, profiles = tuple(work), tuple(profiles)
    if (not 1 <= len(work) <= 16 or type(parallel) is not int
            or not 1 <= parallel <= min(4,len(work))
            or type(context_reserve) is not int or context_reserve < 1024):
        raise PlanRejected("invalid plan bounds")
    if len({p.profile_id for p in profiles}) != len(profiles):
        raise PlanRejected("duplicate profile")
    ids = set()
    for w in work:
        if (not isinstance(w,Work) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}",w.task_id)
                or w.task_id in ids or w.role not in {"research","engineering","verification","synthesis"}
                or not isinstance(w.prompt,str) or not w.prompt.strip()
                or len(w.prompt.encode("utf-8")) > 8*1024*1024
                or type(w.output_tokens) is not int or not 256 <= w.output_tokens <= 32768):
            raise PlanRejected("invalid work")
        ids.add(w.task_id)
    candidates = []
    for p in profiles:
        try:
            tasks = tuple(Planned(w,count_tokens(p,w)) for w in work)
            if any(type(t.prompt_tokens) is not int or t.prompt_tokens < 1 for t in tasks):
                continue
            total = max(t.prompt_tokens+t.work.output_tokens+context_reserve for t in tasks)
            eligible = select_profiles([p],prompt_tokens=total-1,output_tokens=1,
                parallel_jobs=parallel,vram_bytes=vram_bytes,reserve_bytes=reserve_bytes)
            if eligible:
                candidates.append((p,tasks))
        except Exception:
            continue
    if not candidates:
        raise PlanRejected("no qualified profile fits all tasks")
    return min(candidates,key=lambda item:(-item[0].successful_tasks_per_minute,
              item[0].p95_seconds,-item[0].task_passes/item[0].task_total,
              -item[0].measured_context_per_slot,item[0].profile_id))

def execute(work, profiles, count_tokens, broker, verify, *, parallel,
            vram_bytes, reserve_bytes, seconds=300, context_reserve=1024):
    """Bounded fan-out; no automatic retry after ambiguous transport outcomes.

    Broker must count the same fully templated prompt, enforce absolute
    deadline and return an attested terminal receipt. Verification is an
    independent caller-owned callback, not worker self-certification.
    """
    if type(seconds) is not int or not 10 <= seconds <= 1800:
        raise PlanRejected("invalid deadline")
    profile, tasks = prepare(work,profiles,count_tokens,parallel=parallel,
         vram_bytes=vram_bytes,reserve_bytes=reserve_bytes,context_reserve=context_reserve)
    deadline = time.monotonic()+seconds
    def one(t):
        w=t.work
        if time.monotonic() >= deadline:
            return {"task_id":w.task_id,"status":"blocked","reason":"deadline"}
        try:
            r=broker(profile,t,deadline)
            if (not isinstance(r,Completion) or r.task_id!=w.task_id
                or r.profile_id!=profile.profile_id or r.model!=profile.model
                or r.terminal is not True or r.finish_reason!="stop"
                or not isinstance(r.slot_receipt,str) or not r.slot_receipt.strip()
                or type(r.prompt_tokens) is not int or r.prompt_tokens!=t.prompt_tokens
                or type(r.completion_tokens) is not int or not 0<r.completion_tokens<=w.output_tokens
                or type(r.reasoning_tokens) is not int or not 0<=r.reasoning_tokens<r.completion_tokens
                or (profile.reasoning_mode=="strict" and r.reasoning_tokens!=0)
                or not isinstance(r.answer,str) or not r.answer.strip()
                or len(r.answer.encode("utf-8"))>1024*1024
                or re.search(r"<\s*/?\s*(think|analysis|reasoning)\b",r.answer,re.I)
                or time.monotonic()>=deadline):
                raise ValueError("unqualified completion")
            checked = verify(w,r)
            if time.monotonic()>=deadline: raise ValueError("deadline")
            return {"task_id":w.task_id,"role":w.role,
                    "status":"verified" if checked is True else "unverified" if checked is None else "rejected",
                    "answer":r.answer if checked is True or checked is None else None,
                    "slot_receipt":r.slot_receipt,"prompt_tokens":r.prompt_tokens,
                    "completion_tokens":r.completion_tokens,"reasoning_tokens":r.reasoning_tokens}
        except Exception:
            return {"task_id":w.task_id,"status":"blocked","reason":"broker_or_verifier_failed"}
    with ThreadPoolExecutor(max_workers=parallel) as pool:
        results=list(pool.map(one,tasks))
    receipts=[r["slot_receipt"] for r in results if "slot_receipt" in r]
    duplicates={x for x in receipts if receipts.count(x)>1}
    if duplicates:
        results=[{"task_id":r["task_id"],"status":"blocked","reason":"duplicate_receipt"}
                 if r.get("slot_receipt") in duplicates else r for r in results]
    return {"profile_id":profile.profile_id,"model":profile.model,
            "context_per_slot":profile.measured_context_per_slot,"parallel_requested":parallel,
            "status":"verified" if all(r["status"]=="verified" for r in results) else "partial",
            "results":results,"admission_granted":False}