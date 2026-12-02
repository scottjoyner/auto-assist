"""Owner-installed composition of the native llama slot protocol and durable queue.

No default installation, endpoint discovery, grants or background threads.
The installer supplies the exclusive bounded transport (method, path, body,
seconds), trusted identity, current memory policy and independently issued
ledger. Raw verbose model diagnostics never escape the transport adapter.
"""
from .heavy_fenced_broker import HeavyFencedBroker
from .heavy_llama_terminal import slot_request,terminal_from_llama
from .heavy_runtime_profile import NativeProfile,check_launch_profile,check_slot_inventory
from .heavy_queued_executor import QueuedHeavyExecutor
from .heavy_task_plan import HeavyTaskPlans
from .heavy_usage import TaskUsageMeter
from .heavy_worker_supervisor import HeavyWorkerSupervisor,Worker
from .lfm3_admitted_runner import AdmissionUnavailable
from .lfm3_agent_canary import ToolUnavailable

class NativeHeavyLane:
    def __init__(self,*,queue,ledger,marker_dir,pin,resolve,authorize_runtime,
                 runtime_identity,request,launch_argv,memory_ready,profile,
                 context_provider,authorize_owner,authorize_worker,worker_ids,
                 output_tokens=4096,seconds=240,reviewer=None,minimum_output_tokens=None,capability_labels=(),priority_age_seconds=30):
        if not isinstance(profile,NativeProfile) or ledger.capacity!=profile.slots or ledger.runtime_id!=pin.runtime_instance_id:
            raise ValueError('owner profile/ledger mismatch')
        if type(output_tokens) is not int or not 1<=output_tokens<profile.context_per_slot or type(seconds) not in (int,float) or not 0<seconds<=300:
            raise ValueError('invalid owner execution budget')
        worker_ids=tuple(worker_ids)
        if len(worker_ids)!=profile.slots:raise ValueError('worker/slot count mismatch')
        self.queue=queue;self.pin=pin;self.resolve=resolve;self.profile=profile
        self.request=request;self.runtime_identity=runtime_identity;self.launch_argv=launch_argv
        self.authorize_runtime=authorize_runtime;self.memory_ready=memory_ready
        def authorized(target):
            return resolve(pin)==target and authorize_runtime(target) is True and runtime_identity(target) is True
        def runtime_ready():
            return memory_ready() is True and check_launch_profile(launch_argv(),profile)['status']=='pass'
        def physical_idle(target,slot):
            if not authorized(target):return False
            rows=request('GET','/slots',None,2)
            return authorized(target) and check_slot_inventory(rows,profile) and any(r['id']==slot and not r['is_processing'] for r in rows)
        def upstream(target,body,remaining,slot):
            if not authorized(target):raise AdmissionUnavailable('native identity unavailable')
            response=request('POST','/v1/chat/completions',slot_request(body,slot,profile.slots),remaining)
            if not authorized(target):raise AdmissionUnavailable('native identity changed')
            return terminal_from_llama(target,response,slot)
        def tokenize(body):
            target=resolve(pin)
            if not authorized(target) or not runtime_ready():raise AdmissionUnavailable('native tokenizer unavailable')
            value=request('POST','/v1/chat/completions/input_tokens',body,5)
            if not authorized(target) or not isinstance(value,dict) or type(value.get('input_tokens')) is not int or value['input_tokens']<=0:
                raise ToolUnavailable('invalid_response')
            return value['input_tokens']
        self.broker=HeavyFencedBroker(ledger,marker_dir,authorized,upstream,context_tokens=profile.context_per_slot,
                                     tokenize=tokenize,memory_ready=runtime_ready,slot_ready=physical_idle,allow_thinking=True)
        self.plans=HeavyTaskPlans(queue,authorize_owner=authorize_owner)
        self.usage=TaskUsageMeter(queue,authorize_owner=authorize_owner)
        executor=QueuedHeavyExecutor(pin=pin,resolve=resolve,complete=self.broker,tokenize=tokenize,
            context_provider=context_provider,authorize_owner=authorize_owner,context_tokens=profile.context_per_slot,
            output_tokens=output_tokens,seconds=seconds,reviewer=reviewer,minimum_output_tokens=minimum_output_tokens,dependency_provider=self.plans.dependency_tool,capability_labels=capability_labels,usage_meter=self.usage,priority_age_seconds=priority_age_seconds)
        self.supervisor=HeavyWorkerSupervisor(queue,[Worker(w,executor) for w in worker_ids],
            authorize_worker=authorize_worker,authorize_owner=authorize_owner,ready=self.ready)

    def available_slots(self):
        try:
            target=self.resolve(self.pin)
            slots=self.broker.available_slots(target)
            if not slots:return ()
            rows=self.request('GET','/slots',None,2)
            if self.runtime_identity(target) is not True or self.resolve(self.pin)!=target or not check_slot_inventory(rows,self.profile):return ()
            idle={r['id'] for r in rows if not r['is_processing']}
            return tuple(slot for slot in slots if slot in idle)
        except Exception:return ()

    def ready(self):
        return bool(self.available_slots())

    def mobile_options(self):
        """Explicit installer injection into register_mobile_agent_routes."""
        return {'heavy_queue':self.queue,'heavy_ready':self.ready}

    def tick(self):
        return self.supervisor.tick(capacity=len(self.available_slots()))
