import sqlite3

import pytest
from test_heavy_graph_archive import open_archive, setup
from test_heavy_graph_restore import reader
from test_heavy_task_queue import ALLOW, queue

from assistx.heavy_graph_archive import GraphSegmentArchive
from assistx.heavy_graph_staging_sink import ExecutionGraphStagingSink
from assistx.heavy_staging_retention import reclaim_archived_staging_segment
from assistx.heavy_task_queue import QueueUnavailable


def reclaim(s,r,auth=lambda *_:True):return reclaim_archived_staging_segment(s,r,authorize=auth)


def test_retire_replay_reopen_and_continue(queue):
    i,d,s,root=setup(queue);a=open_archive(s,root);a.tick();r=reader(a,s);batch=next(r.segments())[0];ack=s.accept(batch)
    assert reclaim(s,r)['removed_events']==3
    s=ExecutionGraphStagingSink(s.path,binding=s.binding,key=s.key,authorize=lambda *_:True)
    assert s.accept(batch)==ack and s.health()['hot_events']==0 and s.health()['nodes']=={}
    with sqlite3.connect(s.path) as c:assert c.execute('SELECT count(*) FROM staging_retired_task').fetchone()[0]==1
    from assistx.heavy_graph_delivery import _envelope
    event=dict(batch['payload']['events'][0],event_id='c'*64,observed_at=batch['payload']['events'][0]['observed_at']+100)
    replay={'binding':s.binding,'after':s.health()['cursor'],'through':s.health()['cursor']+1,'events':[event]}
    with pytest.raises(QueueUnavailable,match='retired task replay'):s.accept(_envelope(s.key,'heavy-graph-batch.v1',replay))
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
    ar=root/'bounded-archive';ar.mkdir(mode=0o700);a=GraphSegmentArchive(ar,source=s,key=b'z'*32,authorize=lambda *_:True);a.tick()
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
    with pytest.raises(QueueUnavailable,match='reconstruction'):ExecutionGraphStagingSink(s.path,binding=s.binding,key=s.key,authorize=lambda *_:True)


def test_keyed_retired_node_index_migration_and_archive_audit(queue):
    from assistx.heavy_staging_retention import audit_staging_retention
    i,d,s,root=setup(queue);a=open_archive(s,root);a.tick();r=reader(a,s)
    assert reclaim(s,r)['removed_events']==3
    report=audit_staging_retention(s,r,authorize=lambda *_:True)
    assert report['status']=='verified' and report['retired_events']==3 and report['retired_nodes']==4 and report['retired_artifacts']==1 and report['retired_batches']==3 and report['retired_tasks']==1
    with sqlite3.connect(s.path) as c:
        node_key=c.execute('SELECT node_key FROM staging_retired_node LIMIT 1').fetchone()[0]
        corrupt=bytes([node_key[0]^1])+node_key[1:]
        c.execute('UPDATE staging_retired_node SET node_key=? WHERE node_key=?',(corrupt,node_key))
    with pytest.raises(QueueUnavailable,match='identity'):audit_staging_retention(s,r,authorize=lambda *_:True)
    with sqlite3.connect(s.path) as c:
        c.execute('UPDATE staging_retired_node SET node_key=? WHERE node_key=?',(node_key,corrupt))
        mac,digest=c.execute('SELECT mac,digest FROM staging_retired_batch LIMIT 1').fetchone()
        bad_digest=bytes([digest[0]^1])+digest[1:]
        c.execute('UPDATE staging_retired_batch SET digest=? WHERE mac=?',(bad_digest,mac))
    with pytest.raises(QueueUnavailable,match='batch identity'):audit_staging_retention(s,r,authorize=lambda *_:True)
    with sqlite3.connect(s.path) as c:c.execute('UPDATE staging_retired_batch SET digest=? WHERE mac=?',(digest,mac))
    assert audit_staging_retention(s,r,authorize=lambda *_:True)['status']=='verified'


def test_legacy_retired_node_index_migrates_to_keyed_fixed_width(queue):
    root=queue.path.parent
    s=ExecutionGraphStagingSink(root/'legacy-retired-node.db',binding='a'*64,key=b'k'*32,authorize=lambda *_:True)
    node='transition:'+'d'*64;mac='e'*64;digest='f'*64
    with sqlite3.connect(s.path) as c:
        c.execute('DROP TABLE staging_retired_node')
        c.execute('CREATE TABLE staging_retired_node (id TEXT PRIMARY KEY) WITHOUT ROWID')
        c.execute('INSERT INTO staging_retired_node VALUES(?)',(node,))
        c.execute('DROP TABLE staging_retired_batch')
        c.execute('CREATE TABLE staging_retired_batch (mac TEXT PRIMARY KEY,through INTEGER NOT NULL UNIQUE,digest TEXT NOT NULL) WITHOUT ROWID')
        c.execute('INSERT INTO staging_retired_batch VALUES(?,?,?)',(mac,1,digest))
        c.execute('UPDATE staging_checkpoint SET cursor=1,event_count=1 WHERE singleton=1')
        c.execute("UPDATE staging_retention SET through=1,archive_binding=?,archive_head=? WHERE id=1",('b'*64,'c'*64))
        c.execute("UPDATE staging_counts SET n=1 WHERE kind='batches'")
    reopened=ExecutionGraphStagingSink(s.path,binding=s.binding,key=s.key,authorize=lambda *_:True)
    with sqlite3.connect(reopened.path) as c:
        assert [r[1] for r in c.execute('PRAGMA table_info(staging_retired_node)')]==['node_key']
        assert c.execute('SELECT node_key FROM staging_retired_node').fetchone()[0]==reopened._retired_node_key(node)
        assert {r[1]:r[2] for r in c.execute('PRAGMA table_info(staging_retired_batch)')}=={'mac':'BLOB','through':'INTEGER','digest':'BLOB'}
        assert c.execute('SELECT mac,through,digest FROM staging_retired_batch').fetchone()==(bytes.fromhex(mac),1,bytes.fromhex(digest))


def test_legacy_staging_graph_node_and_edge_ids_migrate_transactionally(queue):
    root=queue.path.parent
    s=ExecutionGraphStagingSink(root/'legacy-staging-graph.db',binding='a'*64,key=b'k'*32,authorize=lambda *_:True)
    task='task:'+'a'*64;event='transition:'+'b'*64
    with sqlite3.connect(s.path) as c:
        c.execute('DROP TABLE staging_edge');c.execute('DROP TABLE staging_node')
        c.execute('CREATE TABLE staging_node (id TEXT PRIMARY KEY,kind TEXT NOT NULL,payload TEXT NOT NULL)')
        c.execute('CREATE TABLE staging_edge (src TEXT NOT NULL,dst TEXT NOT NULL,relation TEXT NOT NULL,PRIMARY KEY(src,dst,relation),FOREIGN KEY(src) REFERENCES staging_node(id),FOREIGN KEY(dst) REFERENCES staging_node(id))')
        c.execute('INSERT INTO staging_node VALUES(?,?,?)',(task,'task','{"status":"queued"}'))
        c.execute('INSERT INTO staging_node VALUES(?,?,?)',(event,'transition','{}'))
        c.execute('INSERT INTO staging_edge VALUES(?,?,?)',(task,event,'HAS_TRANSITION'))
        c.execute('UPDATE staging_checkpoint SET cursor=1,event_count=1 WHERE singleton=1')
        c.execute("UPDATE staging_counts SET n=1 WHERE kind='edges'");c.executemany('INSERT INTO staging_counts VALUES(?,?)',[('task',1),('transition',1)])
    reopened=ExecutionGraphStagingSink(s.path,binding=s.binding,key=s.key,authorize=lambda *_:True)
    with sqlite3.connect(reopened.path) as c:
        assert {r[1]:r[2] for r in c.execute('PRAGMA table_info(staging_node)')}=={'id':'BLOB','kind':'TEXT','payload':'TEXT'}
        assert {r[1]:r[2] for r in c.execute('PRAGMA table_info(staging_edge)')}=={'src':'BLOB','dst':'BLOB','relation':'TEXT'}
        assert c.execute('SELECT kind,payload FROM staging_node WHERE id=?',(reopened._node_key(task),)).fetchone()==('task','{"status":"queued"}')
        assert c.execute('SELECT src,dst,relation FROM staging_edge').fetchone()==(reopened._node_key(task),reopened._node_key(event),'HAS_TRANSITION')
        assert c.execute('PRAGMA foreign_key_check').fetchall()==[]
    assert reopened.audit_counts()['status']=='verified'


def test_legacy_staging_database_without_retired_task_table_reopens(queue):
    _,_,s,_=setup(queue)
    with sqlite3.connect(s.path) as c:c.execute('DROP TABLE staging_retired_task')
    reopened=ExecutionGraphStagingSink(s.path,binding=s.binding,key=s.key,authorize=lambda *_:True)
    with sqlite3.connect(reopened.path) as c:
        assert c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='staging_retired_task'").fetchone() is not None
    assert reopened.audit_counts()['status']=='verified'


def test_legacy_empty_staging_schema_without_counts_and_task_tombstones_reopens(queue):
    _,_,s,_=setup(queue)
    with sqlite3.connect(s.path) as c:
        c.execute('DROP TABLE staging_counts')
        c.execute('DROP TABLE staging_retired_task')
    reopened=ExecutionGraphStagingSink(s.path,binding=s.binding,key=s.key,authorize=lambda *_:True)
    assert reopened.audit_counts()['status']=='verified'
