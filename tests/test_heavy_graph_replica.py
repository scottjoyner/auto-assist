import pytest
from assistx.heavy_graph_replica import replicate_archive,verify_replica,import_replica
from assistx.heavy_graph_restore import restore_archive
from assistx.heavy_task_queue import QueueUnavailable
from test_heavy_graph_archive import setup,open_archive
from test_heavy_graph_restore import reader
from test_heavy_task_queue import queue


def prepare(queue):
    _,_,s,root=setup(queue);a=open_archive(s,root);a.tick();r=reader(a,s);rep=root.parent/'replica';rep.mkdir(mode=0o755)
    args=dict(source_binding=r.source_binding,source_key=r.source_key,key=r.key,cursor=r.cursor,head=r.head,replica_id='fixture',authorize=lambda *_:True)
    return s,r,rep,args


def test_replica_exact_replay_import_and_original_archive_unavailable(queue):
    s,r,rep,args=prepare(queue)
    first=replicate_archive(r,rep,replica_id='fixture',authorize=lambda *_:True);assert first['new_segments']==1
    assert first['receipt']['payload']['retention_authorized'] is False
    assert replicate_archive(r,rep,replica_id='fixture',authorize=lambda *_:True)['new_segments']==0
    r.root.rename(r.root.with_suffix('.offline'));s.path.rename(s.path.with_suffix('.offline'))
    assert verify_replica(rep,**args)==first['receipt']
    restored=import_replica(rep,rep.parent/'imported',authorize_import=lambda *_:True,**args)
    assert restore_archive(restored,rep.parent/'restored.db',authorize=lambda *_:True)['cursor']==3
    assert all(p.name.startswith('segment-') for p in rep.iterdir())


def test_replica_tamper_never_overwritten_and_import_rejected(queue):
    _,r,rep,args=prepare(queue);replicate_archive(r,rep,replica_id='fixture',authorize=lambda *_:True)
    p=next(rep.iterdir());p.write_bytes(b'corrupt')
    with pytest.raises(QueueUnavailable):replicate_archive(r,rep,replica_id='fixture',authorize=lambda *_:True)
    assert p.read_bytes()==b'corrupt'
    with pytest.raises(QueueUnavailable):import_replica(rep,rep.parent/'imported',authorize_import=lambda *_:True,**args)
    assert not (rep.parent/'imported').exists()


def test_replica_auth_denied_and_wrong_head(queue):
    _,r,rep,args=prepare(queue)
    with pytest.raises(QueueUnavailable):replicate_archive(r,rep,replica_id='fixture',authorize=lambda *_:False)
    assert not list(rep.iterdir())
    replicate_archive(r,rep,replica_id='fixture',authorize=lambda *_:True)
    with pytest.raises(QueueUnavailable):verify_replica(rep,**dict(args,head='f'*64))


def test_receipt_exact_destination_and_fresh_readback(queue):
    from assistx.heavy_graph_replica import validate_replica_receipt
    import shutil
    _,r,rep,args=prepare(queue);receipt=replicate_archive(r,rep,replica_id='fixture',authorize=lambda *_:True)['receipt']
    assert validate_replica_receipt(receipt,rep,**args)['retention_authorized'] is False
    other=rep.parent/'other';shutil.copytree(rep,other)
    with pytest.raises(QueueUnavailable,match='scope'):validate_replica_receipt(receipt,other,**args)
    with pytest.raises(QueueUnavailable):validate_replica_receipt(receipt,rep,**dict(args,replica_id='other'))
    p=next(rep.iterdir());p.write_bytes(b'corrupt')
    with pytest.raises(QueueUnavailable):validate_replica_receipt(receipt,rep,**args)
