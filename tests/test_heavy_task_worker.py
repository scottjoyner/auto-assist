from concurrent.futures import ThreadPoolExecutor
import threading
from assistx.heavy_task_queue import HeavyTaskQueue
from assistx.heavy_task_worker import run_one
from test_heavy_task_queue import queue,RESULT,ALLOW,evidence

def test_two_workers_return_distinct_results(queue):
    a=queue.submit('a','1','first');b=queue.submit('b','1','second');barrier=threading.Barrier(2,timeout=3)
    def execute(owner,ident,query,remaining):
        assert remaining>0;barrier.wait();return evidence(ident,query)
    with ThreadPoolExecutor(2) as p:
        r=list(p.map(lambda i:run_one(queue,'worker-'+str(i),authorize_worker=ALLOW,authorize_owner=ALLOW,ready=lambda:True,execute=execute),range(2)))
    assert {x['task_id'] for x in r}=={a['task_id'],b['task_id']}
    assert queue.get('a',a['task_id'])['result']['answer']=='first'
    assert queue.get('b',b['task_id'])['result']['answer']=='second'
def test_no_dispatch_on_revocation_and_no_ambiguous_retry(queue):
    a=queue.submit('a','1','first')
    def execute(*_):raise AssertionError('must not dispatch')
    r=run_one(queue,'worker',authorize_worker=ALLOW,authorize_owner=lambda _:False,ready=lambda:True,execute=execute)
    assert r['status']=='hold' and r['reason']=='authorization_or_readiness_changed'
    assert queue.get('a',a['task_id'])['status']=='hold'
    assert run_one(queue,'worker',authorize_worker=ALLOW,authorize_owner=ALLOW,ready=lambda:True,execute=execute) is None


def test_missing_artifact_quarantines_worker_result(queue):
    a=queue.submit('a','1','task')
    result=run_one(queue,'w',authorize_worker=ALLOW,authorize_owner=ALLOW,ready=lambda:True,execute=lambda *_:RESULT)
    assert result['status']=='hold' and result['reason']=='missing_durable_artifact'
    assert queue.get('a',a['task_id'])['status']=='hold'
