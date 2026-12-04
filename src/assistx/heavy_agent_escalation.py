"""Bounded correction of model-only action proposals.

Candidates and inference transport are provisioned by an authorized caller.
This adapter neither admits a runtime nor executes a proposed action.
Only an attested terminal model response can trigger another inference.
"""
from dataclasses import dataclass
import json
import time
from .lfm3_agent_canary import parse_json

class EscalationHold(RuntimeError):
    pass

@dataclass(frozen=True)
class Candidate:
    profile_id: str
    model: str

@dataclass(frozen=True)
class Proposal:
    profile_id: str
    model: str
    content: str
    terminal: bool
    finish_reason: str
    receipt_id: str
    prompt_tokens: int
    completion_tokens: int

class AdaptiveChooser:
    def __init__(self,candidates,broker,*,max_calls=3,token_budget=16384):
        self.candidates=tuple(candidates)
        if (not 1<=len(self.candidates)<=4
            or any(not isinstance(c,Candidate) or not c.profile_id or not c.model for c in self.candidates)
            or len({c.profile_id for c in self.candidates})!=len(self.candidates)
            or type(max_calls) is not int or not 1<=max_calls<=8
            or type(token_budget) is not int or not 1<=token_budget<=262144):
            raise ValueError("invalid escalation policy")
        self.broker=broker
        self.max_calls=max_calls
        self.token_budget=token_budget
        self.trace=[]
        self._receipts=set()
        self._fenced=False

    def __call__(self,payload,deadline):
        if self._fenced:
            raise EscalationHold("previous inference unresolved")
        options=payload.get("actions")
        if not isinstance(options,dict) or not options:
            raise EscalationHold("no approved actions")
        feedback=None
        calls=0
        used=0
        for candidate in self.candidates:
            # One constrained correction on the original model, then diversify.
            for _ in range(2):
                if calls>=self.max_calls or used>=self.token_budget or time.monotonic()>=deadline:
                    raise EscalationHold("inference budget exhausted")
                calls+=1
                request={"task":payload,"correction":feedback,
                         "instruction":"Select exactly one approved action. Return only JSON with the action key."}
                try:
                    r=self.broker(candidate,request,deadline,self.token_budget-used)
                except Exception as exc:
                    self._fenced=True
                    raise EscalationHold("inference transport unresolved") from exc
                if (not isinstance(r,Proposal) or r.profile_id!=candidate.profile_id
                    or r.model!=candidate.model or r.terminal is not True
                    or not isinstance(r.receipt_id,str) or not r.receipt_id.strip()
                    or r.receipt_id in self._receipts
                    or type(r.prompt_tokens) is not int or r.prompt_tokens<1
                    or type(r.completion_tokens) is not int or r.completion_tokens<0):
                    self._fenced=True
                    raise EscalationHold("untrusted terminal receipt")
                self._receipts.add(r.receipt_id)
                used+=r.prompt_tokens+r.completion_tokens
                if used>self.token_budget or time.monotonic()>=deadline:
                    raise EscalationHold("inference budget exhausted")
                reason="invalid_json"
                if r.finish_reason=="stop":
                    try:
                        data=parse_json(r.content)
                        if set(data)!={"action"} or not isinstance(data["action"],str):
                            reason="invalid_schema"
                        elif data["action"] not in options:
                            reason="unapproved_action"
                        else:
                            self.trace.append({"profile_id":candidate.profile_id,"reason":"accepted",
                                "tokens":r.prompt_tokens+r.completion_tokens})
                            return json.dumps(data,separators=(",",":"))
                    except ValueError:
                        pass
                else:
                    reason="incomplete_generation"
                self.trace.append({"profile_id":candidate.profile_id,"reason":reason,
                    "tokens":r.prompt_tokens+r.completion_tokens})
                feedback=reason
        raise EscalationHold("no valid action proposal")
