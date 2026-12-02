"""Bind a queued request to the admitted heavy loop and atomic artifact custody.

All runtime identities, context, tools and tokenization are trusted installer
inputs. No automatic write-capable tools or provider access is granted here.
"""
import hashlib
import json
from .heavy_worker_loop import run_heavy_worker
from .lfm3_agent_canary import ToolUnavailable

class QueuedHeavyExecutor:
    def __init__(self,*,pin,resolve,complete,tokenize,context_provider,authorize_owner,
                 context_tokens=131072,output_tokens=4096,seconds=240):
        self.pin=pin;self.resolve=resolve;self.complete=complete;self.tokenize=tokenize
        self.context_provider=context_provider;self.authorize_owner=authorize_owner
        self.context_tokens=context_tokens;self.output_tokens=output_tokens;self.seconds=seconds
    def __call__(self,owner,task_id,query,remaining):
        if self.authorize_owner(owner) is not True:raise ToolUnavailable('identity_mismatch')
        target=self.resolve(self.pin)
        def resolve(pin):
            if self.authorize_owner(owner) is not True:raise ToolUnavailable('identity_mismatch')
            return self.resolve(pin)
        context,tools=self.context_provider(owner,query)
        result=run_heavy_worker(task=query,context=context,target=target,resolve=resolve,
            complete=self.complete,tokenize=self.tokenize,tools=tools,context_tokens=self.context_tokens,
            output_tokens=self.output_tokens,seconds=min(self.seconds,remaining),enable_thinking=True)
        if resolve(self.pin)!=target:raise ToolUnavailable('identity_mismatch')
        # Unknown or failed physical execution must remain HOLD, not a terminal partial.
        if result['reason'] in ('worker_unavailable','invalid_broker_receipt','deadline','admission_changed'):
            raise ToolUnavailable('incomplete')
        result['answer']=result['answer'] or ''
        raw=json.dumps(result,ensure_ascii=False,allow_nan=False,sort_keys=True,separators=(',',':'))
        ref='sha256:'+hashlib.sha256((task_id+'\n'+raw).encode()).hexdigest()
        return {'status':result['status'],'answer':result['answer'],'artifact_ref':ref,
                'worker_receipt_count':len(result['receipts']),'model':target.provider_model},result
