import sqlite3
import pytest
from assistx.heavy_replica_retention import reclaim_replica_backed_segment
from assistx.heavy_graph_replica import replicate_archive
from assistx.heavy_task_queue import QueueUnavailable
from test_heavy_graph_archive import setup,open_archive
from test_heavy_graph_restore import reader
from test_heavy_task_queue import queue


def prepare(queue):
    i,d,s,root=setup(queue);a=open_archive(s,root);a.tick();r=reader(a,s);rep=root.parent/'replica';rep.mkdir(mode=0o755)
    receipt=replicate_archive(r,rep,replica_id='fixture',authorize=lambda *_:True)['receipt']
    args=dict(replica=rep,replica_id='fixture',receipt=receipt,authorize_replica=lambda *_:True,authorize_retention=lambda *_:True)
    return i,d,s,r,rep,args


def test_replica_gated_both_layers(queue):
    i,d,s,r,rep,args=prepare(queue)
    result=reclaim_replica_backed_segment(d,r,**args);assert result['removed_payloads']==3 and result['replica_readback_verified'] and not result['production_retention_authorized']
    result=reclaim_replica_backed_segment(s,r,**args);assert result['removed_events']==3 and s.health()['hot_events']==0
    assert reclaim_replica_backed_segment(d,r,**args)['status']=='idle'

@pytest.mark.parametrize('layer',['inbox','staging'])
@pytest.mark.parametrize('failure',['denied','missing','tampered','late'])
def test_replica_gate_failures_leave_payloads_intact(queue,layer,failure,monkeypatch):
    i,d,s,r,rep,args=prepare(queue);target=d if layer=='inbox' else s;p=next(rep.iterdir())
    if failure=='denied':args['authorize_retention']=lambda *_:False
    elif failure=='missing':p.unlink()
    elif failure=='tampered':p.write_bytes(b'corrupt')
    elif failure=='late':
        import assistx.heavy_replica_retention as mod
        original=mod.validate_replica_receipt;calls=[]
        def late(*a,**kw):
            if calls:p.write_bytes(b'corrupt')
            calls.append(1);return original(*a,**kw)
        monkeypatch.setattr(mod,'validate_replica_receipt',late)
    with pytest.raises(QueueUnavailable):reclaim_replica_backed_segment(target,r,**args)
    with sqlite3.connect(i.path) as c:assert c.execute('SELECT count(*) FROM inbox_event').fetchone()[0]==3 and c.execute('SELECT through FROM inbox_retention').fetchone()[0]==0
    assert s.health()['events']==3 and s.health()['nodes']['transition']==3
