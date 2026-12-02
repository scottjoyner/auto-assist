"""Bind a queued request to the admitted heavy loop and atomic artifact custody.

All runtime identities, context, tools and tokenization are trusted installer
inputs. No automatic write-capable tools or provider access is granted here.
"""
import hashlib
import json
import time
from .heavy_result_review import IndependentModelReview,_REVIEW_ACTION
from .heavy_deterministic_verification import check_integer_sum,apply_integer_sum_check
from .heavy_worker_loop import run_heavy_worker
from .heavy_capability import WorkerCapabilities
from .lfm3_agent_canary import ToolUnavailable

class QueuedHeavyExecutor:
    def __init__(self,*,pin,resolve,complete,tokenize,context_provider,authorize_owner,
                 context_tokens=131072,output_tokens=4096,seconds=240,reviewer=None,minimum_output_tokens=None,dependency_provider=None,capability_labels=(),usage_meter=None,priority_age_seconds=None):
        self.pin=pin;self.resolve=resolve;self.complete=complete;self.tokenize=tokenize
        self.context_provider=context_provider;self.authorize_owner=authorize_owner
        self.context_tokens=context_tokens;self.output_tokens=output_tokens;self.seconds=seconds
        if reviewer is not None and (not isinstance(reviewer,IndependentModelReview) or not reviewer.separate_from(pin)):
            raise ValueError('invalid independent reviewer')
        self.reviewer=reviewer
        self.dependency_provider=dependency_provider;self.dependency_aware=callable(dependency_provider)
        self.capabilities=WorkerCapabilities(capability_labels,context_tokens)
        self.usage_meter=usage_meter
        if priority_age_seconds is not None and (type(priority_age_seconds) is not int or not 1<=priority_age_seconds<=300):raise ValueError('invalid scheduling age bound')
        self.priority_age_seconds=priority_age_seconds
        self.minimum_output_tokens=output_tokens if minimum_output_tokens is None else minimum_output_tokens
        if type(self.minimum_output_tokens) is not int or not 1<=self.minimum_output_tokens<=output_tokens:raise ValueError('invalid output floor')
    def __call__(self,owner,task_id,query,remaining):
        deadline=time.monotonic()+min(self.seconds,remaining)
        if self.authorize_owner(owner) is not True:raise ToolUnavailable('identity_mismatch')
        target=self.resolve(self.pin)
        def resolve(pin):
            if self.authorize_owner(owner) is not True:raise ToolUnavailable('identity_mismatch')
            return self.resolve(pin)
        context,tools=self.context_provider(owner,query)
        if self.dependency_aware:
            tool=self.dependency_provider(owner,task_id)
            if tool is not None:
                if 'plan_predecessors' in tools:raise ToolUnavailable('invalid_response')
                # Fetch now: missing or oversized dependency evidence must not
                # dispatch a successor using an incomplete predecessor snapshot.
                snapshot=tool.call()
                from .heavy_worker_loop import ReadTool
                tools={**tools,'plan_predecessors':ReadTool('Verified predecessor artifacts',lambda:snapshot,required=True)}
        available=deadline-time.monotonic()
        if available<=0:raise ToolUnavailable('timeout')
        # Reserve review time, but never let it consume the entire primary budget.
        primary_seconds=available if self.reviewer is None else available-min(self.reviewer.seconds,available/3)
        complete=self.complete if self.usage_meter is None else self.usage_meter.wrap(owner,task_id,self.complete)
        result=run_heavy_worker(task=query,context=context,target=target,resolve=resolve,
            complete=complete,tokenize=self.tokenize,tools=tools,context_tokens=self.context_tokens,
            output_tokens=self.output_tokens,seconds=primary_seconds,enable_thinking=True,minimum_output_tokens=self.minimum_output_tokens)
        if resolve(self.pin)!=target:raise ToolUnavailable('identity_mismatch')
        # Unknown or failed physical execution must remain HOLD, not a terminal partial.
        if result['reason'] in ('worker_unavailable','invalid_broker_receipt','deadline','admission_changed'):
            raise ToolUnavailable('incomplete')
        if result['status']=='completed':
            apply_integer_sum_check(result,check_integer_sum(query,result['answer']))
        if self.reviewer is not None and result['status']=='completed':
            def authorized():return resolve(self.pin)==target
            review_complete=None if self.usage_meter is None else self.usage_meter.wrap(owner,task_id,self.reviewer.complete,role='review')
            review,receipt=self.reviewer(primary=target,query=query,context=context,result=result,authorize=authorized,remaining=deadline-time.monotonic(),complete_override=review_complete,owner=owner)
            if not authorized():raise ToolUnavailable('identity_mismatch')
            if receipt:result['receipts'].append(receipt)
            result['observations'].append({'action':_REVIEW_ACTION,'status':'ok' if review['verdict']!='unavailable' else 'unavailable','data':review})
            verdict=review['verdict']
            if verdict!='supported':
                result['status']='partial';result['reason']='independent_review_'+verdict
            label={'supported':'Second-model review: supported by supplied evidence (not a deterministic proof).','contradicted':'Second-model review: contradicted. Candidate answer is disputed.','insufficient':'Second-model review: insufficient evidence. Candidate answer is unverified.','unavailable':'Second-model review: unavailable. Candidate answer is unverified.'}[verdict]
            original=result['answer'] or ''
            prefix=label+'\n\n'
            if len((prefix+original).encode())>65536:
                # Keep the full candidate in sealed evidence; never claim a truncated answer is complete.
                result['observations'].append({'action':'__review_candidate__','status':'ok','data':{'answer':original}})
                original=original.encode()[:60000].decode('utf-8',errors='ignore')+'\n[Excerpt; full candidate in artifact.]'
                result['status']='partial';result['reason']=result['reason'] or 'review_answer_budget'
            result['answer']=prefix+original
        if time.monotonic()>deadline:raise ToolUnavailable('timeout')
        result['answer']=result['answer'] or ''
        raw=json.dumps(result,ensure_ascii=False,allow_nan=False,sort_keys=True,separators=(',',':'))
        ref='sha256:'+hashlib.sha256((task_id+'\n'+raw).encode()).hexdigest()
        return {'status':result['status'],'answer':result['answer'],'artifact_ref':ref,
                'worker_receipt_count':len(result['receipts']),'model':target.provider_model},result
