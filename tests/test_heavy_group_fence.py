import multiprocessing,sqlite3,time
from concurrent.futures import ThreadPoolExecutor
import pytest
from assistx.heavy_task_queue import HeavyTaskQueue,QueueUnavailable,QueueConflict
from test_heavy_task_queue import queue,ALLOW,evidence


def claim_in_process(path,worker,barrier,output):
    q=HeavyTaskQueue(path);barrier.wait(5)
    c=q.claim(worker,authorize=ALLOW,resource_group='gpu',group_budget=1)
    output.put((worker,c))


def test_cross_process_atomic_group_ceiling_and_restart_hold(queue):
    queue.register_resource_groups({'gpu':1},{'w0':'gpu','w1':'gpu'})
    queue.submit('a','one','first');queue.submit('b','two','second')
    ctx=multiprocessing.get_context('spawn');barrier=ctx.Barrier(2);out=ctx.Queue()
    procs=[ctx.Process(target=claim_in_process,args=(str(queue.path),w,barrier,out)) for w in ('w0','w1')]
    for p in procs:p.start()
    for p in procs:p.join(10);assert p.exitcode==0
    claims=[out.get(timeout=2) for _ in procs];assert sum(c is not None for _,c in claims)==1
    worker,c=next((w,c) for w,c in claims if c is not None);other=next(w for w,x in claims if x is None)
    reopened=HeavyTaskQueue(queue.path);assert reopened.resource_group_health()==[{'name':'gpu','capacity':1,'occupied':1,'held':0}]
    with sqlite3.connect(queue.path) as db:db.execute('UPDATE heavy_request SET deadline=? WHERE id=?',(time.time()-1,c['task_id']))
    assert reopened.resource_group_health()[0]['held']==1
    assert reopened.claim(other,authorize=ALLOW,resource_group='gpu',group_budget=1) is None
    with pytest.raises(QueueUnavailable):reopened.claim(other,authorize=ALLOW)


def test_terminal_artifact_releases_capacity_and_policy_cannot_drift(queue):
    queue.register_resource_groups({'gpu':1},{'w0':'gpu','w1':'gpu'})
    a=queue.submit('a','one','first');queue.submit('a','two','second')
    c=queue.claim('w0',authorize=ALLOW,resource_group='gpu',group_budget=1)
    assert queue.claim('w1',authorize=ALLOW,resource_group='gpu',group_budget=1) is None
    r,artifact=evidence(c['task_id']);queue.finish('w0',c['task_id'],c['claim_token'],r,authorize=ALLOW,artifact=artifact)
    assert queue.resource_group_health()[0]['occupied']==0
    assert queue.claim('w1',authorize=ALLOW,resource_group='gpu',group_budget=1) is not None
    with pytest.raises(QueueConflict):queue.register_resource_groups({'gpu':2},{'w0':'gpu'})
    with pytest.raises(QueueConflict):queue.register_resource_groups({'other':1},{'w0':'other'})
    assert queue.resource_group_health()==[{'name':'gpu','capacity':1,'occupied':1,'held':0}]


def test_lower_live_budget_blocks_even_with_larger_static_ceiling(queue):
    queue.register_resource_groups({'gpu':2},{'w0':'gpu','w1':'gpu'})
    queue.submit('a','one','first');queue.submit('a','two','second')
    assert queue.claim('w0',authorize=ALLOW,resource_group='gpu',group_budget=1) is not None
    assert queue.claim('w1',authorize=ALLOW,resource_group='gpu',group_budget=1) is None
    assert queue.claim('w1',authorize=ALLOW,resource_group='gpu',group_budget=2) is not None
