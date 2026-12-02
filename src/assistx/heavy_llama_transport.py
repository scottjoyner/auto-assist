"""Candidate adapter for pinned patched llama.cpp; owner supplies exclusive transport.

No listener, admission, credential or HTTP client is provisioned here. The
request callback must enforce deadlines, pin runtime identity and reject redirects.
"""
import re
from .lfm3_fenced_broker import TerminalResult
from .lfm3_agent_canary import ToolUnavailable

class HeavyLlamaTransport:
    def __init__(self,request,*,runtime_identity):
        self.request=request;self.runtime_identity=runtime_identity

    def __call__(self,target,body,seconds,slot):
        if self.runtime_identity(target) is not True or type(slot) is not int or slot<0:
            raise ToolUnavailable('identity_mismatch')
        if not isinstance(body,dict) or 'id_slot' in body or 'n' in body or 'n_predict' in body or body.get('stream') is not False:
            raise ToolUnavailable('invalid_response')
        response=self.request('/v1/chat/completions',{**body,'id_slot':slot,'n':1},seconds)
        if not isinstance(response,dict) or response.get('model')!=target.provider_model or self.runtime_identity(target) is not True:
            raise ToolUnavailable('identity_mismatch')
        proof=response.get('fleet_slot_receipt');choices=response.get('choices')
        if not isinstance(proof,dict) or set(proof)!={'id_slot','terminal','truncated'} or type(proof['id_slot']) is not int or proof['id_slot']!=slot or proof['terminal'] is not True or proof['truncated'] is not False:
            raise ToolUnavailable('incomplete')
        if not isinstance(choices,list) or len(choices)!=1 or not isinstance(choices[0],dict):raise ToolUnavailable('invalid_response')
        c=choices[0];m=c.get('message')
        if c.get('finish_reason')!='stop' or not isinstance(m,dict) or m.get('role')!='assistant' or not isinstance(m.get('content'),str) or m.get('tool_calls') or m.get('function_call'):
            raise ToolUnavailable('incomplete')
        content=m['content']
        if re.search(r'<\s*/?\s*(think|analysis|reasoning)\b',content,re.I):raise ToolUnavailable('reasoning_rejected')
        reasoning=any(bool(m.get(k)) for k in ('reasoning_content','reasoning','thinking'))
        return TerminalResult(target,content,'stop',reasoning,True,slot)
