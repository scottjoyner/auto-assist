"""Owner-bounded output reservation using the exact runtime tokenizer.

Never remove the task, system instructions, or evidence to make a prompt fit.
The desired output reservation may be reduced to an explicit owner floor.
Each accepted reservation is measured again against the actual request body.
"""
import time
from .lfm3_agent_canary import ToolUnavailable


def fit_output_budget(body,*,tokenize,context_tokens,minimum_output_tokens,deadline,authorize):
    desired=body['max_tokens']
    if type(desired) is not int or type(minimum_output_tokens) is not int or not 1<=minimum_output_tokens<=desired<context_tokens:raise ValueError('invalid output reservation')
    candidate=dict(body)
    for _ in range(3):
        if authorize() is not True:raise ToolUnavailable('identity_mismatch')
        if time.monotonic()>=deadline:raise ToolUnavailable('timeout')
        measured=tokenize(candidate)
        if authorize() is not True:raise ToolUnavailable('identity_mismatch')
        if time.monotonic()>=deadline:raise ToolUnavailable('timeout')
        if type(measured) is not int or measured<=0:return None
        remaining=context_tokens-measured
        if candidate['max_tokens']<=remaining:return candidate,measured
        if remaining<minimum_output_tokens or candidate['max_tokens']==minimum_output_tokens:return None
        candidate=dict(candidate,max_tokens=max(minimum_output_tokens,min(remaining,candidate['max_tokens']-1)))
    return None
