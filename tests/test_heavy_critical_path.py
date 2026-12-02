import sqlite3,time
from assistx.heavy_task_plan import HeavyTaskPlans
from assistx.heavy_capability import WorkerCapabilities
from test_heavy_task_queue import queue,ALLOW,evidence

NODES=[{'name':'root','query':'critical root','depends_on':[]},{'name':'middle','query':'middle','depends_on':['root']},{'name':'join','query':'join','depends_on':['middle','side']},{'name':'side','query':'side','depends_on':[]}]

def test_critical_path_precedes_newer_independent_work_but_aged_fifo_wins(queue):
    old=queue.submit('a','old','ordinary');p=HeavyTaskPlans(queue,authorize_owner=ALLOW);plan=p.submit('b','plan',NODES,ready=lambda:True)
    c=queue.claim('w0',authorize=ALLOW,allow_dependencies=True,priority_age_seconds=30)
    assert c['query']=='critical root'
    r,a=evidence(c['task_id']);queue.finish('w0',c['task_id'],c['claim_token'],r,authorize=ALLOW,artifact=a)
    with sqlite3.connect(queue.path) as db:db.execute('UPDATE heavy_request SET created=? WHERE id=?',(time.time()-45,old['task_id']))
    assert queue.claim('w1',authorize=ALLOW,allow_dependencies=True,priority_age_seconds=30)['task_id']==old['task_id']
    assert queue.claim('w2',authorize=ALLOW,allow_dependencies=True,priority_age_seconds=30)['query'] in ('middle','side')

def test_critical_path_never_overrides_capability_or_dependency_gates(queue):
    p=HeavyTaskPlans(queue,authorize_owner=ALLOW);p.submit('a','plan',NODES,ready=lambda:True,requirements={'root':WorkerCapabilities(('long-context',),131072)})
    c=queue.claim('small',authorize=ALLOW,allow_dependencies=True,priority_age_seconds=30,capabilities=WorkerCapabilities((),32768))
    assert c['query']=='side'
    assert queue.claim('small2',authorize=ALLOW,allow_dependencies=True,priority_age_seconds=30,capabilities=WorkerCapabilities((),32768)) is None
    assert queue.claim('large',authorize=ALLOW,allow_dependencies=True,priority_age_seconds=30,capabilities=WorkerCapabilities(('long-context',),131072))['query']=='critical root'

def test_legacy_fifo_unchanged(queue):
    a=queue.submit('a','old','ordinary');HeavyTaskPlans(queue,authorize_owner=ALLOW).submit('b','plan',NODES,ready=lambda:True)
    assert queue.claim('w',authorize=ALLOW,allow_dependencies=True)['task_id']==a['task_id']
