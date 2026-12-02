"""Request-scoped authenticated LFM3 delegation into the durable heavy queue.

No mutable owner state, implicit worker admission, or synchronous heavy inference.
The installer supplies the authorization and exact current worker resolver.
"""
import hashlib
import re
import time
import uuid
from .heavy_delegation_adapter import render_delegated_result
from .lfm3_admitted_runner import AdmissionUnavailable
from .lfm3_agent_canary import ToolUnavailable

class OwnerQueuedRunner:
    def __init__(self,runner,queue,*,authorize_owner,resolve,ready):
        self.runner=runner;self.queue=queue;self.authorize_owner=authorize_owner;self.resolve=resolve;self.ready=ready
    def __call__(self,owner,key,query):
        began=time.monotonic()
        if self.authorize_owner(owner) is not True:raise AdmissionUnavailable('owner not authorized')
        if not isinstance(key,str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}',key):raise ValueError('invalid idempotency key')
        namespaced='std:'+hashlib.sha256(key.encode()).hexdigest()
        old=self.queue.lookup_submission(owner,namespaced,query)
        if self.authorize_owner(owner) is not True:raise AdmissionUnavailable('owner not authorized')
        if old is not None:
            receipt={'task_id':old['task_id'],'task_status':old['status']}
            answer=render_delegated_result([{'action':'delegate','status':'ok','data':receipt}])
            duration=round((time.monotonic()-began)*1000)
            return {'schema_version':'agent-response.v1','request_id':uuid.uuid4().hex,'status':'partial','answer':answer,'stop_reason':'evidence_incomplete','verification':{'status':'not_checked','scope':None,'reason':None},'activity':[{'step':1,'action':'delegate','status':'ok','duration_ms':duration,'error':None}],'metrics':{'duration_ms':duration,'model_calls':0,'tool_calls':1},'delegated_task':old}
        def delegate(target,task):
            if self.authorize_owner(owner) is not True or self.resolve(target.pin)!=target or task!=query:
                raise ToolUnavailable('identity_mismatch')
            def available():return self.authorize_owner(owner) is True and self.resolve(target.pin)==target and self.ready() is True
            result=self.queue.submit(owner,namespaced,task,ready=available)
            if self.authorize_owner(owner) is not True:raise ToolUnavailable('identity_mismatch')
            return {'task_id':result['task_id'],'task_status':result['status']}
        result=self.runner(query,delegate_override=delegate)
        if self.authorize_owner(owner) is not True:raise AdmissionUnavailable('owner not authorized')
        if any(x['action']=='delegate' and x['status']=='ok' for x in result['activity']):
            saved=self.queue.lookup_submission(owner,namespaced,query)
            if self.authorize_owner(owner) is not True:raise AdmissionUnavailable('owner not authorized')
            if saved is not None:
                result['delegated_task']=saved
        return result
