import sqlite3
import pytest
from assistx.heavy_staging_retention import reclaim_archived_staging_segment
from assistx.heavy_graph_staging_sink import ExecutionGraphStagingSink
from assistx.heavy_graph_archive import GraphSegmentArchive
from assistx.heavy_task_queue import QueueUnavailable
from test_heavy_graph_archive import setup,open_archive
from test_heavy_graph_restore import reader
from test_heavy_task_queue import queue,ALLOW


def reclaim(s,r,auth=lambda *_:True):return reclaim_archived_staging_segment(s,r,authorize=auth)


def test_retire_replay_reopen_and_continue(queue):
    i,d,s,root=setup(queue);a=open_archive(s,root);a.tick();r=reader(a,s);batch=next(r.segments())[0];ack=s.accept(batch)
    assert reclaim(s,r)['removed_events']==3
    s=ExecutionGraphStagingSink(s.path,binding=s.binding,key=s.key,authorize=ALLOW)
    assert s.accept(batch)==ack and s.health()['hot_events']==0 and s.health()['nodes']=={'task':1}
    assert s.audit_counts()['status']=='verified'
    queue.submit('a','new','query');i.tick(queue);d.tick(lambda b,_:s.accept(b));a.tick()
    assert reclaim(s,reader(a,s))['through']==4 and s.health()['events']==4 and s.health()['hot_events']==0
    assert s.audit_counts()['status']=='verified'


def test_retention_mismatch_and_revocation_atomic(queue):
    _,_,s,root=setup(queue);a=open_archive(s,root);a.tick();r=reader(a,s)
    with pytest.raises(QueueUnavailable):reclaim(s,r,lambda *_:False)
    with sqlite3.connect(s.path) as c:c.execute("UPDATE staging_node SET payload='{}' WHERE kind='transition'")
    with pytest.raises(QueueUnavailable):reclaim(s,r)
    assert s.health()['events']==3
    with sqlite3.connect(s.path) as c:assert c.execute('SELECT count(*) FROM staging_retired_node').fetchone()[0]==0


def test_staging_capacity_rollover_preserves_live_task_and_replay(queue):
    import hashlib
    from assistx.heavy_graph_delivery import _envelope
    root=queue.path.parent
    s=ExecutionGraphStagingSink(root/'bounded.db',binding='a'*64,key=b'k'*32,authorize=ALLOW,max_events=100)
    def tag(kind,n):return hashlib.sha256(f'{kind}:{n}'.encode()).hexdigest()
    def event(n,previous,status,number):return {'schema':'heavy-execution-transition.v1','event_id':tag('event',number),'task_ref':tag('task',n),'previous':previous,'status':status,'observed_at':1700000000.0+number}
    def batch(after,events):return _envelope(s.key,'heavy-graph-batch.v1',{'binding':s.binding,'after':after,'through':after+len(events),'events':events})
    b=batch(0,[event(n,None,'queued',n) for n in range(100)]);ack=s.accept(b)
    next_batch=batch(100,[event(n,'queued','running',100+n) for n in range(100)])
    with pytest.raises(QueueUnavailable,match='capacity'):s.accept(next_batch)
    ar=root/'bounded-archive';ar.mkdir(mode=0o700);a=GraphSegmentArchive(ar,source=s,key=b'z'*32,authorize=ALLOW);a.tick()
    assert reclaim(s,reader(a,s))['removed_events']==100
    assert s.accept(b)==ack and s.health()['hot_events']==0
    s.accept(next_batch);a.tick();assert reclaim(s,reader(a,s))['through']==200
    with sqlite3.connect(s.path) as c:
        assert c.execute('SELECT count(*) FROM staging_node WHERE kind=\'task\' AND payload=\'{"status":"running"}\'').fetchone()[0]==100
        assert c.execute('SELECT count(*) FROM staging_retired_batch').fetchone()[0]==2
    assert s.health()['events']==200 and s.health()['hot_events']==0 and s.audit_counts()['status']=='verified'


def test_retired_counter_loss_fails_closed(queue):
    _,_,s,root=setup(queue);a=open_archive(s,root);a.tick();reclaim(s,reader(a,s))
    with sqlite3.connect(s.path) as c:c.execute('DROP TABLE staging_counts')
    with pytest.raises(QueueUnavailable,match='reconstruction'):ExecutionGraphStagingSink(s.path,binding=s.binding,key=s.key,authorize=ALLOW)
