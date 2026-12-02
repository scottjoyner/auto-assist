import json,time
from concurrent.futures import ThreadPoolExecutor
import threading
from assistx.heavy_queued_executor import QueuedHeavyExecutor
from assistx.heavy_task_worker import run_one
from assistx.heavy_task_queue import HeavyTaskQueue
from assistx.heavy_worker_loop import ReadTool
from assistx.lfm3_admitted_runner import RuntimePin,AdmittedTarget,BrokerResult
from test_heavy_task_queue import queue,ALLOW
T=AdmittedTarget(RuntimePin('x1','r1','m1','sha256:'+'a'*64),'ornith',1,int(time.time()*1000)+60000)

def test_concurrent_queued_loop_atomic_custody(queue):
    a=queue.submit('a','1','first');b=queue.submit('b','1','second');barrier=threading.Barrier(2,timeout=3)
    def complete(t,body,seconds):
        p=json.loads(body['messages'][1]['content']);task=p['task']
        if 'check' in p['available']:
            barrier.wait();v={'action':'check','answer':''};receipt=task+'-1'
        else:
            assert p['observations'][0]['data']['source']==task
            v={'action':'final','answer':task+' result'};receipt=task+'-2'
        return BrokerResult(t,json.dumps(v),'stop',receipt,True)
    executor=QueuedHeavyExecutor(pin=T.pin,resolve=lambda _:T,complete=complete,tokenize=lambda _:81074,
        context_provider=lambda owner,q:('retrieved context',{'check':ReadTool('check',lambda:{'source':q})}),authorize_owner=ALLOW)
    with ThreadPoolExecutor(2) as p:r=list(p.map(lambda i:run_one(queue,'w'+str(i),authorize_worker=ALLOW,authorize_owner=ALLOW,ready=lambda:True,execute=executor),range(2)))
    assert all(x['status']=='completed' for x in r)
    reopened=HeavyTaskQueue(queue.path)
    for owner,task,query in [('a',a,'first'),('b',b,'second')]:
        view=reopened.get(owner,task['task_id']);artifact=reopened.artifact(owner,task['task_id'])
        assert view['result']['artifact_ref']==artifact['artifact_ref']
        assert artifact['artifact']['answer']==query+' result'
        assert reopened.artifact('other',task['task_id']) is None

def test_unknown_worker_execution_holds(queue):
    a=queue.submit('a','1','first')
    ex=QueuedHeavyExecutor(pin=T.pin,resolve=lambda _:T,complete=lambda *_:None,tokenize=lambda _:100,
        context_provider=lambda *_:('',{}),authorize_owner=ALLOW)
    assert run_one(queue,'w',authorize_worker=ALLOW,authorize_owner=ALLOW,ready=lambda:True,execute=ex)['status']=='hold'
    assert queue.get('a',a['task_id'])['status']=='hold'
    assert queue.artifact('a',a['task_id']) is None
