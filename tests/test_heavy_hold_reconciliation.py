import time,sqlite3,json
import pytest
from assistx.heavy_hold_reconciliation import reconcile_retired_hold
from assistx.heavy_task_queue import HeavyTaskQueue,QueueConflict,QueueUnavailable
from assistx.heavy_task_plan import HeavyTaskPlans
from assistx.heavy_graph_projection import export_transition_page
from assistx.heavy_graph_inbox import ExecutionProjectionInbox
from test_heavy_task_queue import queue,ALLOW,evidence


def proof(snapshot):
    now=time.time()
    return {**{k:snapshot[k] for k in ('claim_binding','worker','resource_group')},'observed_at':now,'expires_at':now+20,'worker_authority_revoked':True,'physical_effects_terminated':True,'proof_ref':'sha256:'+'a'*64}


def held(queue):
    queue.register_resource_groups({'gpu':1},{'old':'gpu','new':'gpu'})
    p=HeavyTaskPlans(queue,authorize_owner=ALLOW)
    plan=p.submit('a','plan',[{'name':'root','query':'root','depends_on':[]},{'name':'join','query':'join','depends_on':['root']}],ready=lambda:True)
    c=queue.claim('old',authorize=ALLOW,resource_group='gpu',group_budget=1);queue.hold('old',c['task_id'],c['claim_token'],authorize=ALLOW)
    return p,plan,c


def test_retirement_releases_capacity_without_replay_and_projects_audit(queue):
    p,plan,c=held(queue);queue.submit('b','next','next')
    r=reconcile_retired_hold(queue,c['task_id'],operator='operator',authorize=ALLOW,verify_retired=proof)
    assert r['status']=='cancelled' and r['worker_retired']
    reopened=HeavyTaskQueue(queue.path);assert reopened.resource_group_health()[0]['occupied']==0
    assert reopened.claim('old',authorize=ALLOW,resource_group='gpu',group_budget=1) is None
    assert reopened.claim('new',authorize=ALLOW,resource_group='gpu',group_budget=1)['query']=='next'
    assert {x['status'] for x in p.get('a',plan['plan_id'])['nodes']}=={'cancelled'}
    result,artifact=evidence(c['task_id'])
    with pytest.raises(QueueConflict):reopened.finish('old',c['task_id'],c['claim_token'],result,authorize=ALLOW,artifact=artifact)
    exported=export_transition_page(reopened,'a',after=0,limit=10,authorize=ALLOW,key=b'x'*32)
    event=next(e for e in exported['events'] if e['previous']=='hold');assert len(event['retirement_ref'])==64
    assert all(x not in json.dumps(exported) for x in ('operator',c['claim_token'],'sha256:'+'a'*64))
    inbox=ExecutionProjectionInbox(queue.path.parent/'hold-inbox.db',source_id='source',owner='a',key=b'x'*32,authorize=ALLOW)
    assert inbox.tick(reopened)['inserted']==6
    with pytest.raises(QueueConflict):reconcile_retired_hold(queue,c['task_id'],operator='operator',authorize=ALLOW,verify_retired=proof)

@pytest.mark.parametrize('change',[{'physical_effects_terminated':False},{'worker_authority_revoked':False},{'claim_binding':'0'*64},{'expires_at':0},{'worker':'new'}])
def test_invalid_retirement_preserves_hold(queue,change):
    _,_,c=held(queue)
    with pytest.raises(QueueUnavailable):reconcile_retired_hold(queue,c['task_id'],operator='operator',authorize=ALLOW,verify_retired=lambda s:{**proof(s),**change})
    assert queue.resource_group_health()[0]['held']==1
    with sqlite3.connect(queue.path) as db:assert db.execute('SELECT count(*) FROM heavy_hold_reconciliation').fetchone()[0]==0


def test_revoked_operator_never_releases(queue):
    _,_,c=held(queue);allowed=[True]
    def verify(s):allowed[0]=False;return proof(s)
    with pytest.raises(QueueUnavailable):reconcile_retired_hold(queue,c['task_id'],operator='operator',authorize=lambda _:allowed[0],verify_retired=verify)
    assert queue.resource_group_health()[0]['held']==1
