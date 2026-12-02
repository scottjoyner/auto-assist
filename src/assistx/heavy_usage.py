"""Durable broker-call accounting. Missing measurements are unknown, never zero.

One record per attempted broker call, including unconfirmed calls. No prompt,
answer, raw reasoning or credentials are stored. Task outcome is joined from
queue custody; a completed task is not proof that its answer is factual.
"""
import math
import re
import time
import uuid
from dataclasses import dataclass
from .heavy_task_queue import QueueUnavailable
from .lfm3_admitted_runner import BrokerResult

@dataclass(frozen=True)
class TokenUsage:
    prompt: int
    completion: int
    def __post_init__(self):
        if type(self.prompt) is not int or type(self.completion) is not int or not 0<self.prompt<=1048576 or not 0<=self.completion<=1048576:raise ValueError('invalid native usage')

def native_usage(response):
    u=response.get('usage')
    if not isinstance(u,dict):return None
    try:
        v=TokenUsage(u.get('prompt_tokens'),u.get('completion_tokens'))
        if type(u.get('total_tokens')) is not int or u['total_tokens']!=v.prompt+v.completion:return None
        return v
    except ValueError:return None

class TaskUsageMeter:
    def __init__(self,queue,*,authorize_owner):
        self.queue=queue;self.authorize_owner=authorize_owner
        with queue._db() as c:
            c.execute('''CREATE TABLE IF NOT EXISTS heavy_usage (attempt TEXT PRIMARY KEY,task_id TEXT NOT NULL,node TEXT NOT NULL,runtime TEXT NOT NULL,model TEXT NOT NULL,role TEXT NOT NULL,started REAL NOT NULL,ended REAL,receipt TEXT UNIQUE,prompt INTEGER,completion INTEGER,state TEXT NOT NULL,FOREIGN KEY(task_id) REFERENCES heavy_request(id))''')
            c.execute('CREATE INDEX IF NOT EXISTS heavy_usage_time ON heavy_usage(started,node)')
    def wrap(self,owner,task_id,complete,*,role='primary'):
        if role not in ('primary','review'):raise ValueError('invalid usage role')
        owner=self.queue._owner(owner)
        def check(c):
            if self.authorize_owner(owner) is not True or c.execute("SELECT 1 FROM heavy_request WHERE id=? AND owner=? AND status='running'",(task_id,owner)).fetchone() is None:raise QueueUnavailable('usage custody unavailable')
        def call(target,body,seconds):
            attempt=uuid.uuid4().hex;started=time.time();pin=target.pin
            with self.queue._db() as c:
                check(c)
                if c.execute('SELECT count(*) FROM heavy_usage WHERE task_id=?',(task_id,)).fetchone()[0]>=16:raise QueueUnavailable('usage attempt budget')
                c.execute('INSERT INTO heavy_usage(attempt,task_id,node,runtime,model,role,started,state) VALUES(?,?,?,?,?,?,?,?)',(attempt,task_id,pin.node_id,pin.runtime_instance_id,target.provider_model,role,started,'unconfirmed'))
            # A crash or exception leaves the attempt unconfirmed, even if no
            # physical dispatch occurred. Never infer token counts from it.
            result=complete(target,body,seconds)
            if not isinstance(result,BrokerResult) or result.target!=target or not isinstance(result.slot_receipt,str) or not result.slot_receipt or len(result.slot_receipt)>256 or result.finish_reason!='stop':return result
            usage=result.usage
            if not isinstance(usage,TokenUsage) or usage.completion>body.get('max_tokens',0):usage=None
            with self.queue._db() as c:
                check(c)
                c.execute('UPDATE heavy_usage SET ended=?,receipt=?,prompt=?,completion=?,state=? WHERE attempt=? AND state=?',(time.time(),result.slot_receipt,usage.prompt if usage else None,usage.completion if usage else None,'measured' if usage else 'receipt_only',attempt,'unconfirmed'))
            return result
        return call
    def report(self,*,authorize,seconds=86400,now=None):
        if authorize() is not True:raise QueueUnavailable('usage report unauthorized')
        if type(seconds) is not int or not 60<=seconds<=604800:raise ValueError('invalid report window')
        now=time.time() if now is None else now
        if type(now) not in (int,float) or not math.isfinite(now):raise ValueError('invalid report time')
        with self.queue._db() as c:
            rows=c.execute('''SELECT u.node,u.model,u.role,q.status,u.state,count(*) calls,sum(u.prompt) prompt_tokens,sum(u.completion) completion_tokens FROM heavy_usage u JOIN heavy_request q ON q.id=u.task_id WHERE u.started>? AND u.started<=? GROUP BY u.node,u.model,u.role,q.status,u.state ORDER BY u.node,u.model,u.role,q.status,u.state''',(now-seconds,now)).fetchall()
            if authorize() is not True:raise QueueUnavailable('usage report unauthorized')
            return {'window_start':now-seconds,'window_end':now,'scope':'instrumented_queue_broker_attempts_only','groups':[dict(r) for r in rows],'outcome_semantics':'current durable task state; completed is not factual verification','unmeasured_semantics':'null token counts; unconfirmed attempts are not proof of dispatch'}
