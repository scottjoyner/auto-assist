import copy,sqlite3
import pytest
from assistx.heavy_graph_inbox import ExecutionProjectionInbox
from assistx.heavy_graph_projection import export_transition_page
from assistx.heavy_task_queue import QueueUnavailable
from test_heavy_task_queue import queue,ALLOW,evidence

KEY=b'x'*32

def inbox(queue,**kw):
    return ExecutionProjectionInbox(queue.path.parent/'inbox.db',source_id='source1',owner='a',key=KEY,authorize=ALLOW,**kw)

def seed(queue):
    a=queue.submit('a','1','private prompt');queue.submit('b','1','other prompt');c=queue.claim('w',authorize=ALLOW);r,artifact=evidence(a['task_id']);queue.finish('w',a['task_id'],c['claim_token'],r,authorize=ALLOW,artifact=artifact)

def page(queue,after=0,limit=2):return export_transition_page(queue,'a',after=after,limit=limit,authorize=ALLOW,key=KEY)

def test_commit_replay_restart_and_owner_isolation(queue):
    seed(queue);dest=inbox(queue);p=page(queue)
    assert dest.apply_page(0,p)['inserted']==2
    reopened=inbox(queue);assert reopened.apply_page(0,p)['status']=='replayed'
    assert reopened.tick(queue)['inserted']==1;assert reopened.tick(queue)['status']=='idle'
    with sqlite3.connect(dest.path) as c:
        assert c.execute('SELECT count(*) FROM inbox_event').fetchone()[0]==3
        assert c.execute('SELECT status FROM inbox_task').fetchone()[0]=='completed'
    for owner,source,key in [('b','source1',KEY),('a','source2',KEY),('a','source1',b'y'*32)]:
        with pytest.raises(QueueUnavailable):ExecutionProjectionInbox(dest.path,source_id=source,owner=owner,key=key,authorize=ALLOW)

def test_bad_page_rolls_back_event_and_cursor(queue):
    seed(queue);dest=inbox(queue);p=page(queue,limit=3);bad=copy.deepcopy(p);bad['events'][1]['task_ref']='b'*64
    with pytest.raises(QueueUnavailable):dest.apply_page(0,bad)
    assert dest.cursor()==0
    with sqlite3.connect(dest.path) as c:assert c.execute('SELECT count(*) FROM inbox_event').fetchone()[0]==0
    assert dest.apply_page(0,p)['inserted']==3
    bad=copy.deepcopy(p);bad['events'][0]['observed_at']+=1
    with pytest.raises(QueueUnavailable):dest.apply_page(0,bad)

def test_revocation_rolls_back(queue):
    seed(queue);dest=inbox(queue);p=page(queue);checks=iter([True,True,False]);dest.authorize=lambda _:next(checks)
    with pytest.raises(QueueUnavailable):dest.apply_page(0,p)
    dest.authorize=ALLOW;assert dest.cursor()==0
