"""Normalize a separately reported reasoning channel, without retaining it.

This is response-envelope validation only. It cannot attest a physical slot,
model custody, or semantic task success. The trusted adapter must supply
those independently. All generated tokens (including reasoning) are charged.
"""
from dataclasses import dataclass
import re

class EnvelopeHold(ValueError):
    pass

@dataclass(frozen=True)
class Final:
    answer: str
    prompt_tokens: int
    completion_tokens: int
    reasoning_tokens: int

def normalize(response, *, model, mode, context_limit, output_budget,
              expected_prompt_tokens=None, context_reserve=1024):
    if (mode not in ("strict","isolated")
        or any(type(x) is not int or x<=0 for x in (context_limit,output_budget))
        or type(context_reserve) is not int or context_reserve<1024
        or (expected_prompt_tokens is not None and
            (type(expected_prompt_tokens) is not int or expected_prompt_tokens<=0))):
        raise EnvelopeHold("invalid envelope policy")
    try:
        choices=response["choices"]
        if response["model"]!=model or not isinstance(choices,list) or len(choices)!=1:
            raise EnvelopeHold("model or choice identity mismatch")
        choice=choices[0]
        msg=choice["message"]
        if (choice["finish_reason"]!="stop" or msg.get("role") not in (None,"assistant")
            or msg.get("tool_calls") or msg.get("function_call") or msg.get("refusal")):
            raise EnvelopeHold("nonterminal or unsupported completion")
        answer=msg["content"]
        if (not isinstance(answer,str) or not answer.strip() or len(answer.encode())>1024*1024
            or re.search(r"<\s*/?\s*(think|analysis|reasoning)\b",answer,re.I)
            or any(marker in answer for marker in ("<|channel|>","<|analysis|>","<|im_start|>"))):
            raise EnvelopeHold("invalid final-answer channel")
        usage=response["usage"]
        n,out=usage["prompt_tokens"],usage["completion_tokens"]
        details=usage.get("completion_tokens_details")
        if details is None:details={}
        if not isinstance(details,dict):raise EnvelopeHold("invalid usage details")
        reason=details.get("reasoning_tokens",0)
        if (type(n) is not int or type(out) is not int or type(reason) is not int
            or not 0<n<=context_limit-output_budget-context_reserve
            or not 0<out<=output_budget or not 0<=reason<out
            or (expected_prompt_tokens is not None and n!=expected_prompt_tokens)):
            raise EnvelopeHold("invalid token accounting")
        total=usage.get("total_tokens")
        if total is not None and (type(total) is not int or total!=n+out):
            raise EnvelopeHold("inconsistent total tokens")
        # Only the qualified reasoning_content field is supported. Other
        # channel formats must be separately qualified, not guessed.
        if msg.get("reasoning") is not None:
            raise EnvelopeHold("unsupported reasoning channel")
        channel=msg.get("reasoning_content")
        if channel is not None and not isinstance(channel,str):
            raise EnvelopeHold("invalid reasoning channel")
        present=bool(channel and channel.strip())
        if present!=(reason>0):
            raise EnvelopeHold("reasoning usage and channel disagree")
        if present and (mode!="isolated" or len(channel.encode())>4*1024*1024):
            raise EnvelopeHold("reasoning not permitted")
        return Final(answer,n,out,reason)
    except (KeyError,TypeError,AttributeError,IndexError,UnicodeError) as exc:
        raise EnvelopeHold("malformed response") from exc
