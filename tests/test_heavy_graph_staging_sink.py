import copy,sqlite3,os
import pytest
from assistx.heavy_graph_staging_sink import ExecutionGraphStagingSink
from assistx.heavy_graph_delivery import _envelope
from assistx.heavy_task_queue import QueueUnavailable
from test_heavy_graph_delivery import delivery,KEY
from test_heavy_graph_inbox import inbox,seed
from test_heavy_task_queue import queue,ALLOW

def sink(queue,d):return ExecutionGraphStagingSink(queue.path.parent/'graph-staging.db',binding=d.binding,key=KEY,authorize=ALLOW)

def test_materializes_graph_and_replays_exact_batch_after_restart(queue):
    seed(queue);i=inbox(queue);i.tick(queue);d=delivery(i);s=sink(queue,d)
    batch=d.pending(limit=2);ack=s.accept(batch)
    # Lost ACK plus new source events must not change the durable pending batch.
    new=queue.submit('a','second','new private prompt');i.tick(queue)
    d=delivery(inbox(queue));s=sink(queue,d)
    assert d.pending(limit=100)==batch and s.accept(batch)==ack
    assert d.acknowledge(ack)['delivered']==2
    assert d.tick(lambda b,_:s.accept(b))['delivered']==2
    assert d.tick(lambda b,_:s.accept(b))['status']=='idle'
    assert s.health()=={'cursor':4,'events':4,'nodes':{'artifact':1,'task':2,'transition':4},'edges':5,'batches':2,'production_graph':False}
    with sqlite3.connect(s.path) as c:
        assert c.execute('PRAGMA foreign_key_check').fetchall()==[]
        assert new['task_id'] not in str(c.execute('SELECT * FROM staging_node').fetchall())

def test_invalid_later_transition_rolls_back_graph_and_receipt(queue):
    seed(queue);i=inbox(queue);i.tick(queue);d=delivery(i);s=sink(queue,d);p=d.pending()
    bad=copy.deepcopy(p['payload']);bad['events'][1]['task_ref']='b'*64
    with pytest.raises(QueueUnavailable):s.accept(_envelope(KEY,'heavy-graph-batch.v1',bad))
    assert s.health()['cursor']==0 and s.health()['nodes']=={} and s.health()['batches']==0
    assert d.acknowledge(s.accept(p))['delivered']==3

def test_refuses_unrelated_database(queue):
    i=inbox(queue);d=delivery(i);p=queue.path.parent/'unrelated.db'
    with sqlite3.connect(p) as c:c.execute('CREATE TABLE graph_nodes(id TEXT)')
    p.chmod(0o600)
    with pytest.raises(QueueUnavailable):ExecutionGraphStagingSink(p,binding=d.binding,key=KEY,authorize=ALLOW)
    with sqlite3.connect(p) as c:assert c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()==[('graph_nodes',)]


def test_incremental_counts_backfill_replay_and_explicit_audit(queue):
    seed(queue);i=inbox(queue);i.tick(queue);d=delivery(i);s=sink(queue,d);p=d.pending()
    ack=s.accept(p);expected=s.health();assert s.audit_counts()['status']=='verified'
    with sqlite3.connect(s.path) as c:c.execute('DROP TABLE staging_counts')
    reopened=sink(queue,d);assert reopened.health()==expected and reopened.accept(p)==ack
    assert reopened.health()==expected and reopened.audit_counts()['status']=='verified'
    with sqlite3.connect(s.path) as c:c.execute("UPDATE staging_counts SET n=n+1 WHERE kind='task'")
    with pytest.raises(QueueUnavailable):reopened.audit_counts()
