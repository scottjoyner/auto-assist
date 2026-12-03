import pytest
from assistx.heavy_graph_encrypted_replica import replicate_encrypted_archive,verify_encrypted_replica,validate_encrypted_replica_receipt,import_encrypted_replica
from assistx.heavy_graph_restore import restore_archive
from assistx.heavy_task_queue import QueueUnavailable
from test_heavy_graph_archive import setup,open_archive
from test_heavy_graph_restore import reader
from test_heavy_task_queue import queue


def prepare(queue):
    _,_,s,root=setup(queue);a=open_archive(s,root);a.tick();r=reader(a,s);rep=root.parent/'encrypted-replica';rep.mkdir(mode=0o755)
    args=dict(source_binding=r.source_binding,source_key=r.source_key,key=r.key,cursor=r.cursor,head=r.head,replica_id='encrypted-fixture',encryption_key=b'e'*32,authorize=lambda *_:True)
    return s,r,rep,args


def test_encrypted_replica_idempotent_readback_and_restore_without_source(queue):
    s,r,rep,args=prepare(queue);result=replicate_encrypted_archive(r,rep,replica_id=args['replica_id'],encryption_key=args['encryption_key'],authorize=args['authorize'])
    receipt=result['receipt'];assert result['new_segments']==1 and receipt['payload']['encryption']=='AES-256-GCM'
    assert receipt['payload']['ciphertext_bytes']>receipt['payload']['plaintext_bytes']
    assert replicate_encrypted_archive(r,rep,replica_id=args['replica_id'],encryption_key=args['encryption_key'],authorize=args['authorize'])['new_segments']==0
    assert validate_encrypted_replica_receipt(receipt,rep,**args)['status']=='verified'
    r.root.rename(r.root.with_suffix('.offline'));s.path.rename(s.path.with_suffix('.offline'))
    imported=import_encrypted_replica(rep,rep.parent/'imported',authorize_import=lambda *_:True,**args)
    assert restore_archive(imported,rep.parent/'restored.db',authorize=lambda *_:True)['cursor']==3
    assert all(p.name.startswith('segment-') for p in rep.iterdir())


def test_encrypted_replica_ciphertext_tamper_and_wrong_key_rejected(queue):
    _,r,rep,args=prepare(queue);receipt=replicate_encrypted_archive(r,rep,replica_id=args['replica_id'],encryption_key=args['encryption_key'],authorize=args['authorize'])['receipt'];p=next(rep.iterdir());raw=p.read_bytes();p.write_bytes(raw[:-2]+b'xx')
    with pytest.raises(QueueUnavailable):verify_encrypted_replica(rep,**args)
    with pytest.raises(QueueUnavailable):validate_encrypted_replica_receipt(receipt,rep,**args)
    p.write_bytes(raw)
    with pytest.raises(QueueUnavailable):verify_encrypted_replica(rep,**dict(args,encryption_key=b'w'*32))


def test_encrypted_replica_authorization_and_key_separation(queue):
    _,r,rep,args=prepare(queue)
    with pytest.raises(QueueUnavailable):replicate_encrypted_archive(r,rep,replica_id=args['replica_id'],encryption_key=args['encryption_key'],authorize=lambda *_:False)
    with pytest.raises(ValueError):replicate_encrypted_archive(r,rep,replica_id=args['replica_id'],encryption_key=r.key,authorize=args['authorize'])
    with pytest.raises(QueueUnavailable):import_encrypted_replica(rep,rep.parent/'denied',authorize_import=lambda *_:False,**args)
    assert not (rep.parent/'denied').exists()


def test_encrypted_receipt_gates_paired_retention(queue):
    from assistx.heavy_replica_retention import reclaim_replica_backed_pair
    from assistx.heavy_graph_encrypted_replica import validate_encrypted_replica_receipt
    from test_heavy_graph_archive import setup,open_archive
    i,d,s,root=setup(queue);a=open_archive(s,root);a.tick();r=reader(a,s)
    rep=root.parent/'encrypted-paired';rep.mkdir(mode=0o755);ek=b'f'*32
    receipt=replicate_encrypted_archive(r,rep,replica_id='encrypted-pair',encryption_key=ek,authorize=lambda *_:True)['receipt']
    validator=lambda receipt,path,**kw:validate_encrypted_replica_receipt(receipt,path,encryption_key=ek,**kw)
    result=reclaim_replica_backed_pair(d,s,r,replica=rep,replica_id='encrypted-pair',receipt=receipt,authorize_replica=lambda *_:True,authorize_retention=lambda *_:True,receipt_validator=validator)
    assert result['status']=='complete' and result['through']==3


def test_encrypted_replica_rejects_extra_unreferenced_files(queue):
    _,r,rep,args=prepare(queue);replicate_encrypted_archive(r,rep,replica_id=args['replica_id'],encryption_key=args['encryption_key'],authorize=args['authorize'])
    (rep/'unreferenced.txt').write_text('not part of the signed archive')
    with pytest.raises(QueueUnavailable,match='unexpected'):verify_encrypted_replica(rep,**args)


def test_encrypted_replica_corruption_between_paired_commits_resumes_safely(queue):
    import sqlite3
    from assistx.heavy_replica_retention import reclaim_replica_backed_pair
    from assistx.heavy_graph_encrypted_replica import validate_encrypted_replica_receipt
    from test_heavy_graph_archive import setup,open_archive
    i,d,s,root=setup(queue);a=open_archive(s,root);a.tick();r=reader(a,s)
    rep=root.parent/'encrypted-paired-interrupted';rep.mkdir(mode=0o755);ek=b'g'*32
    receipt=replicate_encrypted_archive(r,rep,replica_id='encrypted-pair-interrupted',encryption_key=ek,authorize=lambda *_:True)['receipt']
    validator=lambda receipt,path,**kw:validate_encrypted_replica_receipt(receipt,path,encryption_key=ek,**kw)
    args=dict(replica=rep,replica_id='encrypted-pair-interrupted',receipt=receipt,authorize_replica=lambda *_:True,authorize_retention=lambda *_:True)
    p=next(rep.iterdir());raw=p.read_bytes();calls=[]
    def corrupt_on_staging_check(receipt,path,**kw):
        calls.append(1)
        if len(calls)==3:p.write_bytes(b'corrupt-after-inbox-commit')
        return validator(receipt,path,**kw)
    with pytest.raises(QueueUnavailable):reclaim_replica_backed_pair(d,s,r,receipt_validator=corrupt_on_staging_check,**args)
    with sqlite3.connect(i.path) as c:assert c.execute('SELECT through FROM inbox_retention').fetchone()[0]==3
    with sqlite3.connect(s.path) as c:assert c.execute('SELECT through FROM staging_retention').fetchone()[0]==0
    p.write_bytes(raw)
    result=reclaim_replica_backed_pair(d,s,r,receipt_validator=validator,**args)
    assert result['status']=='complete' and result['through']==3 and result['reconciled_layers']==1
