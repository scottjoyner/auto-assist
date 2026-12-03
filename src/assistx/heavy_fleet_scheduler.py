"""Bounded cross-runtime assignment over one trusted queue.

Installer groups physical shared-resource domains and supplies fresh capacity
and admission checks. Efficiency is a tie-breaker, not a runtime grant or an
accuracy estimate. No discovery, launch, provider credentials or new grants.
"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import math
import re
import threading
import time
from .heavy_capability import WorkerCapabilities
from .heavy_task_worker import run_one
from .lfm3_admitted_runner import AdmittedTarget,RuntimePin

@dataclass(frozen=True)
class FleetWorker:
    identity: str
    group: str
    pin: RuntimePin
    execute: object
    resolve: object
    ready: object

class FleetHeavyScheduler:
    def __init__(self,queue,workers,*,group_capacity,group_limits,authorize_owner,authorize_worker,efficiency=None,priority_age_seconds=30):
        self.queue=queue;self.workers=tuple(workers);self.group_capacity=dict(group_capacity)
        if not 1<=len(self.workers)<=16 or len({w.identity for w in self.workers})!=len(self.workers) or not 1<=priority_age_seconds<=300 or type(priority_age_seconds) is not int:raise ValueError('invalid fleet scheduler')
        for w in self.workers:
            if not isinstance(w,FleetWorker) or not isinstance(w.pin,RuntimePin) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}',w.identity) or w.group not in self.group_capacity or not isinstance(getattr(w.execute,'capabilities',None),WorkerCapabilities) or not all(callable(x) for x in (w.execute,w.resolve,w.ready,self.group_capacity[w.group])):raise ValueError('invalid fleet worker policy')
        if not isinstance(group_limits,dict) or set(group_limits)!=set(self.group_capacity):raise ValueError('explicit resource group ceilings required')
        self.queue.register_resource_groups(group_limits,{w.identity:w.group for w in self.workers})
        self.authorize_owner=authorize_owner;self.authorize_worker=authorize_worker;self.efficiency=efficiency;self.age=priority_age_seconds;self._lock=threading.Lock()
    def _target(self,w):
        try:
            if self.authorize_worker(w.identity) is not True or w.ready() is not True:return None
            t=w.resolve(w.pin)
            if isinstance(t,AdmittedTarget) and t.pin==w.pin and type(t.expires_at_ms) is int and t.expires_at_ms>int(time.time()*1000):return t
        except Exception:pass
        return None
    def _rates(self):
        if self.efficiency is None:return {}
        try:
            report=self.efficiency();end=report['window_end'];now=time.time()
            if type(end) not in (int,float) or not 0<=now-end<=60 or report.get('scope')!='instrumented_queue_broker_attempts_only':return {}
            rates={};duplicates=set()
            for r in report['groups']:
                key=(r['node'],r['runtime'],r['model']);rate=r['completed_output_tokens_per_broker_second']
                if r['role']!='primary' or r['sample_status']!='sufficient' or r['completed_measured_tasks']<5 or r['unconfirmed'] or type(rate) not in (int,float) or not math.isfinite(rate) or rate<=0:continue
                if key in rates:duplicates.add(key)
                rates[key]=rate
            return {k:v for k,v in rates.items() if k not in duplicates}
        except Exception:return {}
    def tick(self):
        if not self._lock.acquire(blocking=False):return {'status':'busy','outcomes':{}}
        try:
            capacities={}
            for group,probe in self.group_capacity.items():
                try:n=probe();capacities[group]=n if type(n) is int and 0<=n<=16 else 0
                except Exception:capacities[group]=0
            budgets=dict(capacities)
            for row in self.queue.resource_group_health():
                if row['name'] in capacities:capacities[row['name']]=max(0,min(capacities[row['name']],row['capacity'])-row['occupied'])
            states=self.queue.worker_scheduling_state([w.identity for w in self.workers])
            skips={w:s['skipped'] for w,s in states.items()}
            targets={w.identity:t for w in self.workers if not states[w.identity]['retired'] and not states[w.identity]['occupied'] and capacities[w.group]>0 and (t:=self._target(w)) is not None}
            rates=self._rates();tasks=self.queue.scheduling_inventory(authorize_owner=self.authorize_owner,priority_age_seconds=self.age)
            available=[w for w in self.workers if w.identity in targets];assignments=[]
            def eligible(w,t):
                caps=w.execute.capabilities
                return capacities[w.group]>0 and caps.context_tokens>=t['required_context'] and set(t['capabilities'])<=set(caps.labels) and (not t['has_dependencies'] or getattr(w.execute,'dependency_aware',False) is True)
            for index,task in enumerate(tasks):
                choices=[w for w in available if eligible(w,task)]
                if not choices:continue
                # Prefer a sufficient smaller worker; conserve scarce capability
                # for remaining tasks. Within equal fit, bounded exploration
                # precedes measured throughput so unknown workers get samples.
                def key(w):
                    cap=w.execute.capabilities;t=targets[w.identity];rate=rates.get((w.pin.node_id,w.pin.runtime_instance_id,t.provider_model),0)
                    scarcity=sum(1 for later in tasks[index+1:] if eligible(w,later) and sum(eligible(other,later) for other in available)==1)
                    return (scarcity,cap.context_tokens,len(set(cap.labels)-set(task['capabilities'])),0 if skips[w.identity]>=3 else 1,-rate,-skips[w.identity],w.identity)
                worker=min(choices,key=key);available.remove(worker);capacities[worker.group]-=1;assignments.append((worker,task['id'],targets[worker.identity],tuple(w.identity for w in choices)))
                for other in choices:skips[other.identity]=0 if other==worker else min(3,skips[other.identity]+1)
            def one(item):
                w,ident,target,choices=item
                try:
                    def ready():return self._target(w)==target
                    if not ready():return 'unavailable'
                    current=self.group_capacity[w.group]()
                    if type(current) is not int or not 1<=current<=16:return 'unavailable'
                    result=run_one(self.queue,w.identity,authorize_worker=self.authorize_worker,authorize_owner=self.authorize_owner,ready=ready,execute=w.execute,task_id=ident,resource_group=w.group,group_budget=min(current,budgets[w.group]),exploration_candidates=choices)
                    return result['status'] if result else 'stale_or_quarantined'
                except Exception:return 'unconfirmed'
            with ThreadPoolExecutor(max_workers=max(1,len(assignments))) as pool:results=list(pool.map(one,assignments))
            counts={v:results.count(v) for v in set(results)};health=self.queue.health()
            return {'status':'hold' if health['unresolved_claims'] or any(k in counts for k in ('hold','partial','blocked','unavailable','unconfirmed')) else 'ok','assigned':len(assignments),'outcomes':counts,'queue':health,'resource_groups':self.queue.resource_group_health()}
        finally:self._lock.release()
