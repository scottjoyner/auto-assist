import os,sqlite3,time,hashlib,json
from concurrent.futures import ThreadPoolExecutor
import pytest
from assistx.heavy_task_queue import HeavyTaskQueue,QueueConflict,QueueUnavailable
@pytest.fixture
def queue(tmp_path):
    d=tmp_path/'private';d.mkdir(mode=0o700);return HeavyTaskQueue(d/'queue.sqlite')
ALLOW=lambda _:True
RESULT={'status':'completed','answer':'verified candidate','artifact_ref':'artifact-1','worker_receipt_count':2,'model':'ornith'}
def evidence(ident,answer=RESULT['answer']):
    artifact={'answer':answer,'receipts':['receipt-1','receipt-2'],'observations':[],'status':'completed','reason':None}
    payload=json.dumps(artifact,ensure_ascii=False,allow_nan=False,sort_keys=True,separators=(',',':'))
    return {**RESULT,'answer':answer,'artifact_ref':'sha256:'+hashlib.sha256((ident+'\n'+payload).encode()).hexdigest()},artifact

def test_restart_idempotency_and_owner_isolation(queue):
    r=queue.submit('a','request-1','investigate');q=HeavyTaskQueue(queue.path)
    assert q.submit('a','request-1','investigate')==r
    assert q.get('b',r['task_id']) is None
    with pytest.raises(QueueConflict):q.submit('a','request-1','different')
    assert q.submit('b','request-1','different')['task_id']!=r['task_id']
def test_parallel_claim_and_fenced_completion(queue):
    for i in range(4):queue.submit('a',str(i),'inspect')
    with ThreadPoolExecutor(4) as p:claims=list(p.map(lambda i:queue.claim('worker-'+str(i),authorize=ALLOW),range(4)))
    assert len({c['task_id'] for c in claims})==4
    for i,c in enumerate(claims):
        with pytest.raises(QueueConflict):queue.finish('worker-'+str(i),c['task_id'],'bad',RESULT,authorize=ALLOW)
        result,artifact=evidence(c['task_id'])
        assert queue.finish('worker-'+str(i),c['task_id'],c['claim_token'],result,authorize=ALLOW,artifact=artifact)['status']=='completed'
    assert queue.claim('worker',authorize=ALLOW) is None
    assert queue.get('a',claims[0]['task_id'])['result']==evidence(claims[0]['task_id'])[0]
def test_expiry_and_ambiguous_running_never_requeued(queue):
    a=queue.submit('a','1','task');b=queue.submit('a','2','task');claim=queue.claim('w',authorize=ALLOW)
    with sqlite3.connect(queue.path) as c:c.execute('UPDATE heavy_request SET deadline=?',(time.time()-1,))
    assert queue.get('a',a['task_id'])['status']=='hold'
    assert queue.get('a',b['task_id'])['status']=='expired'
    assert queue.claim('w',authorize=ALLOW) is None
    with pytest.raises(QueueConflict):queue.finish('w',claim['task_id'],claim['claim_token'],RESULT,authorize=ALLOW)
def test_queued_only_cancel_and_authorization(queue):
    a=queue.submit('a','1','task');b=queue.submit('a','2','task')
    assert queue.cancel('a',a['task_id'])['status']=='cancelled'
    with pytest.raises(QueueUnavailable):queue.claim('w',authorize=lambda _:False)
    c=queue.claim('w',authorize=ALLOW);assert c['task_id']==b['task_id']
    assert queue.cancel('a',b['task_id'])['status']=='running'
    with pytest.raises(ValueError):queue.finish('w',c['task_id'],c['claim_token'],{**RESULT,'worker_receipt_count':0},authorize=ALLOW)
    assert queue.get('a',b['task_id'])['status']=='running'

def test_immediate_hold_is_durable_and_cannot_complete(queue):
    a=queue.submit('a','1','task');c=queue.claim('w',authorize=ALLOW)
    with pytest.raises(QueueConflict):queue.hold('w',a['task_id'],'bad',authorize=ALLOW)
    assert queue.hold('w',a['task_id'],c['claim_token'],authorize=ALLOW)['status']=='hold'
    reopened=HeavyTaskQueue(queue.path)
    assert reopened.get('a',a['task_id'])['status']=='hold'
    assert reopened.claim('w',authorize=ALLOW) is None
    with pytest.raises(QueueConflict):reopened.finish('w',a['task_id'],c['claim_token'],RESULT,authorize=ALLOW)


def test_artifact_required_and_transition_custody(queue):
    a=queue.submit('a','1','task');c=queue.claim('w',authorize=ALLOW)
    with pytest.raises(ValueError):queue.finish('w',a['task_id'],c['claim_token'],RESULT,authorize=ALLOW)
    result,artifact=evidence(a['task_id'])
    queue.finish('w',a['task_id'],c['claim_token'],result,authorize=ALLOW,artifact=artifact)
    assert [x['status'] for x in queue.transitions('a',a['task_id'])]==['queued','running','completed']
    assert queue.transitions('other',a['task_id']) is None
    assert queue.artifact('a',a['task_id'])['artifact']==artifact

def test_global_limits_retain_idempotency_and_hold(tmp_path):
    d=tmp_path/'private';d.mkdir(mode=0o700)
    q=HeavyTaskQueue(d/'q',max_active_per_owner=1,max_active_total=2,max_retained=3)
    a=q.submit('a','1','task');b=q.submit('b','1','task')
    with pytest.raises(QueueUnavailable):q.submit('c','1','task')
    assert q.submit('a','1','task',ready=lambda:False)==a
    q.cancel('a',a['task_id']);c=q.submit('c','1','task')
    q.cancel('c',c['task_id'])
    with pytest.raises(QueueUnavailable):q.submit('c','2','new')
    assert q.submit('a','1','task',ready=lambda:False)['status']=='cancelled'
    assert q.get('b',b['task_id'])['status']=='queued'
