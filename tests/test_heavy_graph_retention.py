import sqlite3

import pytest
from test_heavy_graph_archive import open_archive, setup
from test_heavy_graph_delivery import delivery
from test_heavy_graph_inbox import inbox
from test_heavy_graph_restore import reader
from test_heavy_task_queue import queue

from assistx.heavy_graph_delivery import GraphDelivery
from assistx.heavy_graph_retention import reclaim_archived_inbox_segment
from assistx.heavy_task_queue import QueueUnavailable


def reclaim(d,r,auth=lambda *_:True):return reclaim_archived_inbox_segment(d,r,authorize=auth)


def test_retention_preserves_sequence_task_state_and_replay(queue):
    i,d,s,root=setup(queue);a=open_archive(s,root);a.tick();r=reader(a,s)
    old=i.cursor();assert reclaim(d,r)['removed_payloads']==3
    i=inbox(queue);d=delivery(i);assert i.cursor()==old and d.pending() is None
    with sqlite3.connect(i.path) as c:
        assert c.execute('SELECT count(*) FROM inbox_event').fetchone()[0]==0
        assert c.execute('SELECT count(*) FROM inbox_retired_event').fetchone()[0]==3
        assert c.execute('SELECT count(*) FROM inbox_task').fetchone()[0]==0
        assert c.execute('SELECT count(*) FROM inbox_retired_task').fetchone()[0]==1
    old_event=next(r.segments())[0]['payload']['events'][0]
    replay=dict(old_event,event_id='c'*64,observed_at=old_event['observed_at']+100)
    with pytest.raises(QueueUnavailable,match='task replay'):i.apply_page(old,{'events':[replay],'next_after':old+1,'has_more':False,'delivery':'requires_idempotent_destination_ack'})
    assert reclaim(d,r)['status']=='idle'
    queue.submit('a','new','query');i.tick(queue);assert d.pending()['payload']['after']==3;d.tick(lambda b,_:s.accept(b));a.tick()
    assert reclaim(d,reader(a,s))['through']==4 and s.health()['events']==4
    with pytest.raises(QueueUnavailable,match='rollback'):reclaim(d,r)
    with pytest.raises(QueueUnavailable,match='bootstrap'):GraphDelivery(i,destination='new-dest',key=b'q'*32,authorize=lambda *_:True)


def test_retention_waits_for_all_destinations(queue):
    # Register a second destination before retention starts.
    i,d,s,root=setup(queue);other=GraphDelivery(i,destination='other',key=b'q'*32,authorize=lambda *_:True);other.pending();a=open_archive(s,root);a.tick();r=reader(a,s)
    with pytest.raises(QueueUnavailable,match='unacknowledged'):reclaim(d,r)
    assert d.pending() is None and other.pending() is not None
    with sqlite3.connect(i.path) as c:assert c.execute('SELECT count(*) FROM inbox_event').fetchone()[0]==3


def test_retention_tamper_or_revocation_does_not_remove_payloads(queue):
    i,d,s,root=setup(queue);a=open_archive(s,root);a.tick();r=reader(a,s)
    with pytest.raises(QueueUnavailable):reclaim(d,r,lambda *_:False)
    with sqlite3.connect(i.path) as c:c.execute("UPDATE inbox_event SET payload='{}' WHERE seq=1")
    with pytest.raises(QueueUnavailable,match='does not match'):reclaim(d,r)
    with sqlite3.connect(i.path) as c:assert c.execute('SELECT count(*) FROM inbox_event').fetchone()[0]==3 and c.execute('SELECT through FROM inbox_retention').fetchone()[0]==0


def test_retired_event_id_cannot_be_reused(queue):
    i,d,s,root=setup(queue);a=open_archive(s,root);a.tick();r=reader(a,s);event=next(r.segments())[0]['payload']['events'][0];reclaim(d,r)
    after=i.cursor();event=dict(event,task_ref='b'*64)
    with pytest.raises(QueueUnavailable,match='replay'):i.apply_page(after,{'events':[event],'next_after':after+1,'has_more':False,'delivery':'requires_idempotent_destination_ack'})


def test_reclamation_restores_hot_capacity_without_resetting_sequence(queue):
    import hashlib

    from test_heavy_graph_restore import reader

    from assistx.heavy_graph_archive import GraphSegmentArchive
    from assistx.heavy_graph_inbox import ExecutionProjectionInbox
    from assistx.heavy_graph_staging_sink import ExecutionGraphStagingSink
    root=queue.path.parent
    i=ExecutionProjectionInbox(root/'capacity.db',source_id='fixture',owner='a',key=b'i'*32,authorize=lambda _:True,max_events=100)
    d=GraphDelivery(i,destination='capacity',key=b'd'*32,authorize=lambda *_:True)
    s=ExecutionGraphStagingSink(root/'capacity-sink.db',binding=d.binding,key=d.key,authorize=lambda _:True)
    def make(n):
        tag=lambda k:hashlib.sha256(f'{k}:{n}'.encode()).hexdigest()
        return {'schema':'heavy-execution-transition.v1','event_id':tag('event'),'task_ref':tag('task'),'previous':None,'status':'queued','observed_at':1700000000.0+n}
    def page(after,events):return {'events':events,'next_after':after+len(events),'has_more':False,'delivery':'requires_idempotent_destination_ack'}
    i.apply_page(0,page(0,[make(n) for n in range(100)]));d.tick(lambda b,_:s.accept(b),limit=100)
    with pytest.raises(QueueUnavailable,match='capacity'):i.apply_page(100,page(100,[make(100)]))
    path=root/'capacity-archive';path.mkdir(mode=0o700);a=GraphSegmentArchive(path,source=s,key=b'z'*32,authorize=lambda _:True);a.tick()
    assert reclaim(d,reader(a,s))['removed_payloads']==100
    i.apply_page(100,page(100,[make(n) for n in range(100,200)]));assert d.pending(limit=100)['payload']['after']==100
    assert d.tick(lambda b,_:s.accept(b),limit=100)['cursor']==200
    a.tick();assert reclaim(d,reader(a,s))['through']==200
    with sqlite3.connect(i.path) as c:assert c.execute('SELECT event_count FROM inbox_checkpoint').fetchone()[0]==200 and c.execute('SELECT count(*) FROM inbox_event').fetchone()[0]==0


def test_late_retention_revocation_rolls_back(queue,monkeypatch):
    i,d,s,root=setup(queue);a=open_archive(s,root);a.tick();r=reader(a,s);allowed=[True];original=r._read
    def read(after):
        result=original(after)
        # Last segment recheck takes place inside the inbox transaction.
        if calls[0]:allowed[0]=False
        calls[0]+=1
        return result
    calls=[0];monkeypatch.setattr(r,'_read',read)
    with pytest.raises(QueueUnavailable):reclaim(d,r,lambda *_:allowed[0])
    with sqlite3.connect(i.path) as c:assert c.execute('SELECT count(*) FROM inbox_event').fetchone()[0]==3 and c.execute('SELECT count(*) FROM inbox_retired_event').fetchone()[0]==0


def test_retention_audit_checks_exact_tombstones_and_hot_tail(queue):
    from assistx.heavy_graph_retention import audit_inbox_retention
    i,d,s,root=setup(queue);a=open_archive(s,root);a.tick();r=reader(a,s);reclaim(d,r)
    queue.submit('a','new','query');i.tick(queue)
    report=audit_inbox_retention(d,r,authorize=lambda *_:True)
    assert report['retired_payloads']==3 and report['hot_payloads']==1 and report['total_events']==4
    assert report['filesystem_compacted'] is False
    with sqlite3.connect(i.path) as c:
        event_key=c.execute('SELECT event_key FROM inbox_retired_event LIMIT 1').fetchone()[0]
        corrupt=bytes([event_key[0]^1])+event_key[1:]
        c.execute('UPDATE inbox_retired_event SET event_key=? WHERE event_key=?',(corrupt,event_key))
    with pytest.raises(QueueUnavailable,match='identity'):audit_inbox_retention(d,r,authorize=lambda *_:True)
    with sqlite3.connect(i.path) as c:
        c.execute('UPDATE inbox_retired_event SET event_key=? WHERE event_key=?',(event_key,corrupt))
        c.execute('DELETE FROM inbox_event WHERE seq=4')
    with pytest.raises(QueueUnavailable,match='sequence incomplete'):audit_inbox_retention(d,r,authorize=lambda *_:True)


def test_retention_audit_detects_archived_hot_corruption(queue):
    from assistx.heavy_graph_retention import audit_inbox_retention
    i,d,s,root=setup(queue);a=open_archive(s,root);a.tick();r=reader(a,s)
    assert audit_inbox_retention(d,r,authorize=lambda *_:True)['hot_payloads']==3
    with sqlite3.connect(i.path) as c:c.execute("UPDATE inbox_event SET payload='{}' WHERE seq=2")
    with pytest.raises(QueueUnavailable,match='archived hot evidence'):audit_inbox_retention(d,r,authorize=lambda *_:True)
