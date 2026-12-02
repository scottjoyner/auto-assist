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
