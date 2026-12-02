"""Bounded owner-installed worker tick; no implicit admission or replay."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import re
import threading
from .heavy_task_worker import run_one

@dataclass(frozen=True)
class Worker:
    identity: str
    execute: object

class HeavyWorkerSupervisor:
    def __init__(self,queue,workers,*,authorize_worker,authorize_owner,ready):
        self.queue=queue
        self.workers=tuple(workers)
        if not 1<=len(self.workers)<=16 or any(not isinstance(w,Worker) or not isinstance(w.identity,str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}',w.identity) or not callable(w.execute) for w in self.workers) or len({w.identity for w in self.workers})!=len(self.workers):
            raise ValueError('invalid owner-configured workers')
        self.authorize_worker=authorize_worker;self.authorize_owner=authorize_owner;self.ready=ready
        self._tick_lock=threading.Lock()
        self._cursor=0

    def tick(self,*,capacity=None):
        """At most one claim per configured worker; no indefinite background loop."""
        if not self._tick_lock.acquire(blocking=False):
            return {'status':'busy','outcomes':{}}
        try:
            limit=len(self.workers) if capacity is None else capacity
            if type(limit) is not int or not 0<=limit<=len(self.workers):raise ValueError('invalid worker capacity')
            if not limit:return {'status':'hold','outcomes':{},'queue':self.queue.health()}
            selected=tuple(self.workers[(self._cursor+i)%len(self.workers)] for i in range(limit))
            self._cursor=(self._cursor+limit)%len(self.workers)
            def one(w):
                try:
                    if self.ready() is not True or self.authorize_worker(w.identity) is not True:
                        return 'unavailable'
                    result=run_one(self.queue,w.identity,authorize_worker=self.authorize_worker,
                                   authorize_owner=self.authorize_owner,ready=self.ready,execute=w.execute)
                    return result['status'] if result else 'idle_or_quarantined'
                except Exception:
                    return 'unconfirmed'
            with ThreadPoolExecutor(max_workers=limit) as pool:
                results=list(pool.map(one,selected))
            # Do not expose query, task identifiers, owner or worker exception.
            counts={state:results.count(state) for state in set(results)}
            health=self.queue.health()
            degraded=any(state in counts for state in ('hold','unconfirmed','unavailable','partial','blocked')) or health['unresolved_claims']>0
            return {'status':'hold' if degraded else 'ok','outcomes':counts,'queue':health}
        finally:
            self._tick_lock.release()
