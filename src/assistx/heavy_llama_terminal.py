"""Validate the pinned llama-server verbose terminal response.

The caller is an exclusive owner-mediated transport, not a public endpoint.
Only sanitized content and terminal slot evidence leave this function; raw
verbose diagnostics can contain prompts and must not be persisted or logged.
"""
from .lfm3_fenced_broker import TerminalResult
from .lfm3_agent_canary import ToolUnavailable
from .heavy_usage import native_usage


def terminal_from_llama(target, response, expected_slot):
    if type(expected_slot) is not int or expected_slot<0 or not isinstance(response,dict) or response.get('model')!=target.provider_model:
        raise ToolUnavailable('identity_mismatch')
    verbose=response.get('__verbose');choices=response.get('choices')
    if not isinstance(verbose,dict) or type(verbose.get('id_slot')) is not int or verbose['id_slot']!=expected_slot:
        raise ToolUnavailable('identity_mismatch')
    if verbose.get('stop') is not True or verbose.get('truncated') is not False:
        raise ToolUnavailable('incomplete')
    if not isinstance(choices,list) or len(choices)!=1 or not isinstance(choices[0],dict):raise ToolUnavailable('invalid_response')
    choice=choices[0];message=choice.get('message')
    if choice.get('finish_reason')!='stop':raise ToolUnavailable('incomplete')
    if not isinstance(message,dict) or message.get('role')!='assistant' or not isinstance(message.get('content'),str) or any(message.get(k) for k in ('tool_calls','function_call')):
        raise ToolUnavailable('invalid_response')
    reasoning=any(bool(message.get(k)) for k in ('reasoning_content','reasoning','thinking'))
    return TerminalResult(target,message['content'],'stop',reasoning,True,expected_slot,native_usage(response))


def slot_request(body,slot,capacity):
    """Inject owner-selected slot and verbose flag; callers cannot override them."""
    if not isinstance(body,dict) or 'id_slot' in body or 'verbose' in body or type(capacity) is not int or not 1<=capacity<=16 or type(slot) is not int or not 0<=slot<capacity or body.get('stream') is not False:
        raise ToolUnavailable('invalid_response')
    return {**body,'id_slot':slot,'verbose':True}
