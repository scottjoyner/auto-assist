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


def test_delivery_sequence_survives_legacy_migration_and_vacuum(queue):
    seed(queue);i=inbox(queue);i.tick(queue);d=delivery(i);first=d.pending(limit=2)
    with sqlite3.connect(i.path) as c:
        c.execute('CREATE TABLE legacy_event(event_id TEXT PRIMARY KEY,task_ref TEXT NOT NULL,payload TEXT NOT NULL)')
        c.execute('INSERT INTO legacy_event(rowid,event_id,task_ref,payload) SELECT seq,event_id,task_ref,payload FROM inbox_event')
        c.execute('DROP TABLE inbox_event');c.execute('ALTER TABLE legacy_event RENAME TO inbox_event')
    reopened=inbox(queue);again=delivery(reopened);assert again.pending()==first
    with sqlite3.connect(reopened.path) as c:c.execute('VACUUM')
    assert again.pending()==first
    def deliver(batch,_):return accept_graph_batch(batch,key=KEY,binding=d.binding,authorize=lambda _:True,commit=lambda *_:True)
    assert again.tick(deliver)['cursor']==2
    assert again.tick(deliver)['cursor']==3
    assert again.pending() is None


@pytest.mark.parametrize('field,value',[('through',True),('through',1.0),('event_count',True),('event_count',1.0)])
def test_ack_type_confusion_rejected(queue,field,value):
    seed(queue);i=inbox(queue);i.tick(queue);d=delivery(i);p=d.pending(limit=1)
    payload={'binding':d.binding,'batch_mac':p['mac'],'through':1,'event_count':1,'status':'committed'};payload[field]=value
    with pytest.raises(QueueUnavailable):d.acknowledge(_envelope(KEY,'heavy-graph-ack.v1',payload))
    assert d.pending()==p


def test_nonfinite_signed_payload_rejected_and_missing_sequence_detected(queue):
    seed(queue);i=inbox(queue);i.tick(queue);d=delivery(i)
    with pytest.raises(QueueUnavailable):d.acknowledge({'payload':{'through':float('nan')},'mac':'a'*64})
    with sqlite3.connect(i.path) as c:c.execute('DELETE FROM inbox_event')
    with pytest.raises(QueueUnavailable):d.pending()
