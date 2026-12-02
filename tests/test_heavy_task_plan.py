import json,sqlite3
import pytest
from assistx.heavy_task_plan import HeavyTaskPlans,validate_plan
from assistx.heavy_task_queue import QueueUnavailable,QueueConflict
from assistx.heavy_queued_executor import QueuedHeavyExecutor
from assistx.heavy_task_worker import run_one
from assistx.lfm3_admitted_runner import BrokerResult
from test_heavy_queued_executor import T
from test_heavy_task_queue import queue,ALLOW,evidence

NODES=[{'name':'alpha','query':'first source','depends_on':[]},{'name':'beta','query':'second source','depends_on':[]},{'name':'join','query':'combine the sources','depends_on':['alpha','beta']}]

def test_parallel_roots_then_join_with_durable_evidence(queue):
    p=HeavyTaskPlans(queue,authorize_owner=ALLOW);plan=p.submit('a','one',NODES,ready=lambda:True)
    assert p.submit('a','one',list(reversed(NODES)),ready=lambda:False)==plan
    assert p.get('b',plan['plan_id']) is None
    a=queue.claim('w0',authorize=ALLOW);b=queue.claim('w1',authorize=ALLOW)
    assert {a['query'],b['query']}=={'first source','second source'}
    assert queue.claim('w2',authorize=ALLOW,allow_dependencies=True) is None
    for worker,claim in [('w0',a),('w1',b)]:
        r,artifact=evidence(claim['task_id'],claim['query']+' result');queue.finish(worker,claim['task_id'],claim['claim_token'],r,authorize=ALLOW,artifact=artifact)
    assert queue.claim('legacy',authorize=ALLOW) is None
    def complete(target,body,remaining):
        payload=json.loads(body['messages'][1]['content']);assert payload['task']=='combine the sources'
        entries=payload['observations'][0]['data']['predecessors'];assert [x['name'] for x in entries]==['alpha','beta'];assert [x['answer'] for x in entries]==['first source result','second source result']
        return BrokerResult(target,'{"action":"final","answer":"combined"}','stop','join-receipt',True)
    ex=QueuedHeavyExecutor(pin=T.pin,resolve=lambda _:T,complete=complete,tokenize=lambda _:100,context_provider=lambda *_:('',{}),authorize_owner=ALLOW,dependency_provider=p.dependency_tool)
    assert run_one(queue,'w2',authorize_worker=ALLOW,authorize_owner=ALLOW,ready=lambda:True,execute=ex)['status']=='completed'
    assert p.get('a',plan['plan_id'])['status']=='completed'
    assert HeavyTaskPlans(queue,authorize_owner=ALLOW).get('a',plan['plan_id'])['status']=='completed'

def test_failed_predecessor_cancels_descendants_and_hold_blocks(queue):
    p=HeavyTaskPlans(queue,authorize_owner=ALLOW);plan=p.submit('a','one',NODES,ready=lambda:True)
    a=queue.claim('w0',authorize=ALLOW);b=queue.claim('w1',authorize=ALLOW)
    queue.hold('w0',a['task_id'],a['claim_token'],authorize=ALLOW)
    assert queue.claim('w2',authorize=ALLOW,allow_dependencies=True) is None
    assert p.get('a',plan['plan_id'])['status']=='hold'
    p.cancel('a',plan['plan_id']);states={n['status'] for n in p.get('a',plan['plan_id'])['nodes']};assert states=={'hold','running','cancelled'}
    plan2=p.submit('b','two',NODES,ready=lambda:True)
    root=next(n for n in plan2['nodes'] if n['name']=='alpha');queue.cancel('b',root['task_id'])
    assert next(n for n in p.get('b',plan2['plan_id'])['nodes'] if n['name']=='join')['status']=='cancelled'

def test_plan_validation_and_atomic_capacity(queue):
    p=HeavyTaskPlans(queue,authorize_owner=ALLOW)
    for bad in [[{'name':'x','query':'q','depends_on':['x']}],[{'name':'x','query':'q','depends_on':['y']},{'name':'y','query':'q','depends_on':['x']}]]:
        with pytest.raises(ValueError):p.submit('a','one',bad,ready=lambda:True)
    assert queue.health()['retained']==0
    for i in range(6):queue.submit('a',str(i),'ordinary')
    with pytest.raises(QueueUnavailable):p.submit('a','one',NODES,ready=lambda:True)
    assert queue.health()['retained']==6

def test_corrupt_dependency_does_not_dispatch(queue):
    p=HeavyTaskPlans(queue,authorize_owner=ALLOW);plan=p.submit('a','one',NODES[:1]+[{'name':'join','query':'join','depends_on':['alpha']}],ready=lambda:True)
    c=queue.claim('w0',authorize=ALLOW);r,a=evidence(c['task_id']);queue.finish('w0',c['task_id'],c['claim_token'],r,authorize=ALLOW,artifact=a)
    with sqlite3.connect(queue.path) as db:db.execute("UPDATE heavy_artifact SET payload='{}'")
    ex=QueuedHeavyExecutor(pin=T.pin,resolve=lambda _:T,complete=lambda *_:pytest.fail('unsafe dispatch'),tokenize=lambda _:100,context_provider=lambda *_:('',{}),authorize_owner=ALLOW,dependency_provider=p.dependency_tool)
    assert run_one(queue,'w1',authorize_worker=ALLOW,authorize_owner=ALLOW,ready=lambda:True,execute=ex)['status']=='hold'


def test_capability_requirements_fence_claims_before_dispatch(queue):
    from assistx.heavy_capability import WorkerCapabilities
    p=HeavyTaskPlans(queue,authorize_owner=ALLOW)
    n=[{'name':'research','query':'large context','depends_on':[]}]
    requirement=WorkerCapabilities(('long-context','graph'),131072)
    plan=p.submit('a','cap',n,ready=lambda:True,requirements={'research':requirement})
    assert queue.claim('legacy',authorize=ALLOW) is None
    assert queue.claim('short',authorize=ALLOW,capabilities=WorkerCapabilities(('long-context','graph'),32768)) is None
    assert queue.claim('missing-tool',authorize=ALLOW,capabilities=WorkerCapabilities(('long-context',),131072)) is None
    assert queue.claim('qualified',authorize=ALLOW,capabilities=WorkerCapabilities(('long-context','graph','review'),131072))['task_id']==plan['nodes'][0]['task_id']
    with pytest.raises(QueueConflict):p.submit('a','cap',n,ready=lambda:True,requirements={'research':WorkerCapabilities(('graph',),32768)})
