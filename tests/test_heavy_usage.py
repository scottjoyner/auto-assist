import json
import pytest
from assistx.heavy_usage import TaskUsageMeter,TokenUsage,native_usage
from assistx.heavy_queued_executor import QueuedHeavyExecutor
from assistx.heavy_task_worker import run_one
from assistx.lfm3_admitted_runner import BrokerResult
from assistx.heavy_task_queue import QueueUnavailable
from test_heavy_queued_executor import T
from test_heavy_task_queue import queue,ALLOW

@pytest.mark.parametrize('usage,expected',[({'prompt_tokens':100,'completion_tokens':7,'total_tokens':107},TokenUsage(100,7)),({'prompt_tokens':True,'completion_tokens':7,'total_tokens':8},None),({'prompt_tokens':100,'completion_tokens':7,'total_tokens':99},None),({},None)])
def test_native_usage(usage,expected):assert native_usage({'usage':usage})==expected

def test_meter_records_measured_missing_and_uncertain_by_durable_outcome(queue):
    meter=TaskUsageMeter(queue,authorize_owner=ALLOW)
    for i,(answer,usage) in enumerate([('ok',TokenUsage(100,7)),('ok',None),('bad',TokenUsage(80,5))]):
        queue.submit('a',str(i),'inspect')
        def complete(t,*_):return BrokerResult(t,json.dumps({'action':'final' if answer=='ok' else 'invalid','answer':answer}),'stop','receipt-'+str(i),True,usage)
        ex=QueuedHeavyExecutor(pin=T.pin,resolve=lambda _:T,complete=complete,tokenize=lambda _:100,context_provider=lambda *_:('',{}),authorize_owner=ALLOW,usage_meter=meter)
        run_one(queue,'w'+str(i),authorize_worker=ALLOW,authorize_owner=ALLOW,ready=lambda:True,execute=ex)
    queue.submit('a','uncertain','inspect')
    def fail(*_):raise TimeoutError()
    ex=QueuedHeavyExecutor(pin=T.pin,resolve=lambda _:T,complete=fail,tokenize=lambda _:100,context_provider=lambda *_:('',{}),authorize_owner=ALLOW,usage_meter=meter)
    assert run_one(queue,'w3',authorize_worker=ALLOW,authorize_owner=ALLOW,ready=lambda:True,execute=ex)['status']=='hold'
    rows={(r['status'],r['state']):r for r in meter.report(authorize=lambda:True)['groups']}
    assert rows['completed','measured']['completion_tokens']==7
    assert rows['completed','receipt_only']['prompt_tokens'] is None
    assert rows['partial','measured']['prompt_tokens']==80
    assert rows['hold','unconfirmed']['completion_tokens'] is None
    with pytest.raises(QueueUnavailable):meter.report(authorize=lambda:False)


def test_runtime_efficiency_requires_distinct_completed_tasks_and_keeps_unknowns(queue):
    import sqlite3,time
    from dataclasses import replace
    meter=TaskUsageMeter(queue,authorize_owner=ALLOW)
    base=time.time()-20
    for i in range(3):
        queue.submit('a',str(i),'inspect')
        def complete(t,*_):return BrokerResult(t,'{"action":"final","answer":"ok"}','stop','rate-receipt-'+str(i),True,TokenUsage(100,20))
        ex=QueuedHeavyExecutor(pin=T.pin,resolve=lambda _:T,complete=complete,tokenize=lambda _:100,context_provider=lambda *_:('',{}),authorize_owner=ALLOW,usage_meter=meter)
        assert run_one(queue,'w'+str(i),authorize_worker=ALLOW,authorize_owner=ALLOW,ready=lambda:True,execute=ex)['status']=='completed'
    # Deterministic fixture elapsed time, not actual GPU measurements.
    with sqlite3.connect(queue.path) as db:db.execute('UPDATE heavy_usage SET started=?,ended=?',(base,base+2))
    row=meter.runtime_efficiency(authorize=lambda:True,min_samples=3)['groups'][0]
    assert row['completed_measured_tasks']==3 and row['completed_output_tokens']==60
    assert row['completed_broker_seconds']==6 and row['completed_output_tokens_per_broker_second']==10
    assert meter.runtime_efficiency(authorize=lambda:True,min_samples=4)['groups'][0]['completed_output_tokens_per_broker_second'] is None
    with pytest.raises(QueueUnavailable):meter.runtime_efficiency(authorize=lambda:False)
