import copy
import sqlite3
import pytest
from assistx.heavy_graph_delivery import GraphDelivery,accept_graph_batch,_envelope
from assistx.heavy_task_queue import QueueUnavailable
from test_heavy_graph_inbox import inbox,seed
from test_heavy_task_queue import queue

KEY=b'd'*32

def delivery(i):return GraphDelivery(i,destination='graph-staging',key=KEY,authorize=lambda *_:True)

def test_signed_batch_survives_lost_ack_and_new_events(queue):
    seed(queue);i=inbox(queue);i.tick(queue);d=delivery(i)
    first=d.pending(limit=2)
    # Separate destination SQLite transaction stands in for an authorized writer.
    db=queue.path.parent/'test-destination.db'
    with sqlite3.connect(db) as c:c.execute('CREATE TABLE events(id TEXT PRIMARY KEY,payload TEXT)');c.execute('CREATE TABLE batches(mac TEXT PRIMARY KEY)')
    def commit(mac,payload):
        with sqlite3.connect(db) as c:
            if c.execute('SELECT 1 FROM batches WHERE mac=?',(mac,)).fetchone():return True
            for e in payload['events']:c.execute('INSERT INTO events VALUES(?,?)',(e['event_id'],str(e)))
            c.execute('INSERT INTO batches VALUES(?)',(mac,))
        return True
    def accept(batch,seconds):return accept_graph_batch(batch,key=KEY,binding=d.binding,authorize=lambda _:True,commit=commit)
    ack=accept(first,1)  # destination committed, sender never got ACK
    reopened=delivery(inbox(queue));assert reopened.pending(limit=100)==first
    assert reopened.tick(accept)['delivered']==2
    assert reopened.tick(accept)['delivered']==1
    assert reopened.tick(accept)['status']=='idle'
    with sqlite3.connect(db) as c:assert c.execute('SELECT count(*) FROM events').fetchone()[0]==3
    with pytest.raises(QueueUnavailable):reopened.acknowledge(ack)

def test_tamper_wrong_destination_and_fake_ack_cannot_advance(queue):
    seed(queue);i=inbox(queue);i.tick(queue);d=delivery(i);p=d.pending()
    altered=copy.deepcopy(p);altered['payload']['events'][0]['observed_at']+=1
    for batch,binding in [(altered,d.binding),(p,'a'*64)]:
        with pytest.raises(QueueUnavailable):accept_graph_batch(batch,key=KEY,binding=binding,authorize=lambda _:True,commit=lambda *_:pytest.fail('invalid dispatch'))
    fake=_envelope(KEY,'heavy-graph-ack.v1',{'binding':d.binding,'batch_mac':p['mac'],'through':1000,'event_count':3,'status':'committed'})
    with pytest.raises(QueueUnavailable):d.acknowledge(fake)
    assert d.pending()==p
    with pytest.raises(QueueUnavailable):d.tick(lambda *_:None)
    assert d.pending()==p

def test_destination_refusal_and_source_revocation_preserve_pending(queue):
    seed(queue);i=inbox(queue);i.tick(queue);d=delivery(i);p=d.pending()
    with pytest.raises(QueueUnavailable):accept_graph_batch(p,key=KEY,binding=d.binding,authorize=lambda _:True,commit=lambda *_:False)
    assert d.pending()==p
    d.authorize=lambda *_:False
    with pytest.raises(QueueUnavailable):d.pending()
    assert delivery(i).pending()==p
