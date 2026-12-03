import json
import pytest
from assistx.heavy_deterministic_verification import check_integer_sum
from assistx.heavy_queued_executor import QueuedHeavyExecutor
from assistx.heavy_task_worker import run_one
from assistx.lfm3_admitted_runner import BrokerResult
from test_heavy_task_queue import queue,ALLOW
from test_heavy_queued_executor import T

@pytest.mark.parametrize('query,candidate,verdict,expected',[('sum integers from 1 to 100','5,050','verified',5050),('sum integers from -5 to -1','-15','verified',-15),('sum integers from -3 to 3','0','verified',0),('sum integers from 1 to 100','51','corrected',5050),('sum integers from 1 to 100','5050 or 51','unparseable',5050),('sum integers from 1 to 100','50,50','unparseable',5050)])
def test_exact_arithmetic_scope(query,candidate,verdict,expected):
    value=check_integer_sum(query,candidate)
    assert value['verdict']==verdict and value['expected']==expected

@pytest.mark.parametrize('q',['sum integers from 1 to 100 and describe fleet health','delegate this calculation to the other worker: sum integers from 1 to 100','sum integers from 9 to 1','how many ready agents?'])
def test_no_broad_verification(q):assert check_integer_sum(q,'5050') is None

@pytest.mark.parametrize('candidate,state',[('5050','completed'),('7','partial'),('about 5050','partial')])
def test_queue_preserves_original_candidate_and_independent_calculation(queue,candidate,state):
    task=queue.submit('owner','sum1','sum integers from 1 to 100')
    ex=QueuedHeavyExecutor(pin=T.pin,resolve=lambda _:T,complete=lambda target,*_:BrokerResult(target,json.dumps({'action':'final','answer':candidate}),'stop','worker-receipt',True),tokenize=lambda _:100,context_provider=lambda *_:('',{}),authorize_owner=ALLOW)
    r=run_one(queue,'w',authorize_worker=ALLOW,authorize_owner=ALLOW,ready=lambda:True,execute=ex)
    assert r['status']==state
    artifact=queue.artifact('owner',task['task_id'])['artifact']
    assert artifact['receipts']==['worker-receipt'] and '5,050' in artifact['answer']
    check=artifact['observations'][-1]['data'];assert check['original_candidate']==candidate and check['expected']==5050
    assert queue.artifact('other',task['task_id']) is None
