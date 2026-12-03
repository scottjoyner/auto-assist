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


def test_paired_retention_converges_both_layers(queue):
    from assistx.heavy_replica_retention import reclaim_replica_backed_pair
    i,d,s,r,rep,args=prepare(queue)
    result=reclaim_replica_backed_pair(d,s,r,**args)
    assert result['status']=='complete' and result['through']==3 and result['completed_segments']==1
    with sqlite3.connect(i.path) as c:assert c.execute('SELECT count(*) FROM inbox_event').fetchone()[0]==0
    assert s.health()['hot_events']==0


def test_paired_retention_resumes_one_database_commit(queue,monkeypatch):
    import assistx.heavy_replica_retention as mod
    i,d,s,r,rep,args=prepare(queue);original=mod.reclaim_replica_backed_segment;calls=[]
    def fail_staging_once(target,*a,**kw):
        if target is s and not calls:calls.append(1);raise QueueUnavailable('injected staging commit interruption')
        return original(target,*a,**kw)
    monkeypatch.setattr(mod,'reclaim_replica_backed_segment',fail_staging_once)
    with pytest.raises(QueueUnavailable,match='interruption'):mod.reclaim_replica_backed_pair(d,s,r,**args)
    with sqlite3.connect(i.path) as c:assert c.execute('SELECT through FROM inbox_retention').fetchone()[0]==3
    with sqlite3.connect(s.path) as c:assert c.execute('SELECT through FROM staging_retention').fetchone()[0]==0
    monkeypatch.setattr(mod,'reclaim_replica_backed_segment',original)
    result=mod.reclaim_replica_backed_pair(d,s,r,**args)
    assert result['status']=='complete' and result['through']==3 and result['reconciled_layers']==1
    with sqlite3.connect(i.path) as c:assert c.execute('SELECT count(*) FROM inbox_event').fetchone()[0]==0
    assert s.health()['hot_events']==0


def test_paired_retention_rejects_multi_segment_or_wrong_head_lead(queue):
    from assistx.heavy_replica_retention import reclaim_replica_backed_pair
    i,d,s,r,rep,args=prepare(queue)
    with sqlite3.connect(i.path) as c:c.execute("UPDATE inbox_retention SET through=2,archive_binding=?,archive_head=? WHERE id=1",(r.binding,'f'*64))
    with pytest.raises(QueueUnavailable):reclaim_replica_backed_pair(d,s,r,**args)
    with sqlite3.connect(i.path) as c:assert c.execute('SELECT count(*) FROM inbox_event').fetchone()[0]==3
    assert s.health()['events']==3
