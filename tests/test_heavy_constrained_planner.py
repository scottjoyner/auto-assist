import json,sqlite3
import pytest
from assistx.heavy_constrained_planner import ConstrainedHeavyPlanner
from assistx.heavy_task_plan import HeavyTaskPlans
from assistx.heavy_task_queue import QueueConflict,QueueUnavailable
from assistx.lfm3_admitted_runner import BrokerResult
from test_heavy_queued_executor import T
from test_heavy_task_queue import queue,ALLOW
from test_heavy_task_plan import NODES


def planner(queue,complete,**kw):
    p=HeavyTaskPlans(queue,authorize_owner=ALLOW)
    args=dict(plans=p,pin=T.pin,resolve=lambda _:T,complete=complete,tokenize=lambda _:100,authorize_owner=ALLOW,approve_node=lambda *_:True,ready=lambda:True,context_tokens=65536)
    return ConstrainedHeavyPlanner(**dict(args,**kw))

def test_planner_receipt_bound_to_durable_original_turn(queue):
    calls=[]
    def complete(t,b,s):
        calls.append(b);return BrokerResult(t,json.dumps({'nodes':NODES}),'stop','planner-receipt',False)
    p=planner(queue,complete);a=p('a','turn','investigate sources');b=p('a','turn','investigate sources')
    assert a==b and len(calls)==1 and len(a['nodes'])==3
    assert queue.health()['retained']==3
    with pytest.raises(QueueConflict):p('a','turn','different request')
    assert len(calls)==1
    with sqlite3.connect(queue.path) as c:assert c.execute('SELECT planner_receipt FROM heavy_plan_origin').fetchone()[0]=='planner-receipt'
    assert planner(queue,complete)('b','turn','investigate sources')['plan_id']!=a['plan_id']

@pytest.mark.parametrize('nodes',[NODES[:2],[dict(NODES[0],runtime='unapproved'),NODES[1]],NODES+[{'name':'extra','query':'unconnected','depends_on':[]}]] )
def test_invalid_or_unreconciled_proposals_create_no_tasks(queue,nodes):
    p=planner(queue,lambda t,*_:BrokerResult(t,json.dumps({'nodes':nodes}),'stop','r',False))
    with pytest.raises((QueueUnavailable,ValueError)):p('a','turn','investigate')
    assert queue.health()['retained']==0

def test_installer_rejects_child_and_invalid_receipt(queue):
    p=planner(queue,lambda t,*_:BrokerResult(t,json.dumps({'nodes':NODES}),'stop','r',False),approve_node=lambda o,q,n:n['name']!='beta')
    with pytest.raises(QueueUnavailable):p('a','turn','investigate')
    p=planner(queue,lambda t,*_:BrokerResult(t,json.dumps({'nodes':NODES}),'stop','r',True))
    with pytest.raises(QueueUnavailable):p('a','turn','investigate')
    assert queue.health()['retained']==0
