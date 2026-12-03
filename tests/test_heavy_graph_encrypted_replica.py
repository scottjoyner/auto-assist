import pytest
from test_heavy_graph_archive import open_archive, setup
from test_heavy_graph_restore import reader
from test_heavy_task_queue import queue

from assistx.heavy_graph_encrypted_replica import (
    import_encrypted_replica,
    replicate_encrypted_archive,
    validate_encrypted_replica_receipt,
    verify_encrypted_replica,
)
from assistx.heavy_graph_restore import restore_archive
from assistx.heavy_task_queue import QueueUnavailable


def prepare(queue):
    _,_,s,root=setup(queue);a=open_archive(s,root);a.tick();r=reader(a,s);rep=root.parent/'encrypted-replica';rep.mkdir(mode=0o755)
    args=dict(source_binding=r.source_binding,source_key=r.source_key,key=r.key,cursor=r.cursor,head=r.head,replica_id='encrypted-fixture',encryption_key=b'e'*32,authorize=lambda *_:True)
    return s,r,rep,args


def test_encrypted_replica_idempotent_readback_and_restore_without_source(queue):
    s,r,rep,args=prepare(queue);result=replicate_encrypted_archive(r,rep,replica_id=args['replica_id'],encryption_key=args['encryption_key'],authorize=args['authorize'])
    receipt=result['receipt'];assert result['new_segments']==1 and receipt['payload']['encryption']=='AES-256-GCM'
    assert receipt['payload']['ciphertext_bytes']==receipt['payload']['plaintext_bytes']+16
    assert receipt['payload']['encrypted_file_bytes']>receipt['payload']['ciphertext_bytes']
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
    from test_heavy_graph_archive import open_archive, setup

    from assistx.heavy_graph_encrypted_replica import validate_encrypted_replica_receipt
    from assistx.heavy_replica_retention import reclaim_replica_backed_pair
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

    from test_heavy_graph_archive import open_archive, setup

    from assistx.heavy_graph_encrypted_replica import validate_encrypted_replica_receipt
    from assistx.heavy_replica_retention import reclaim_replica_backed_pair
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


def test_encrypted_replica_rejects_authenticated_wrong_segment_position(queue):
    import base64
    import json
    import secrets

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    from assistx.heavy_graph_delivery import _canonical
    from assistx.heavy_graph_encrypted_replica import _aad
    _,r,rep,args=prepare(queue);replicate_encrypted_archive(r,rep,replica_id=args['replica_id'],encryption_key=args['encryption_key'],authorize=args['authorize'])
    p=next(rep.iterdir());env=json.loads(p.read_bytes());nonce=base64.b64decode(env['nonce']);cipher=base64.b64decode(env['ciphertext'])
    plain=AESGCM(args['encryption_key']).decrypt(nonce,cipher,_aad(args['source_binding'],env['archive_binding'],args['replica_id'],0))
    wrong_after=7;new_nonce=secrets.token_bytes(12);env['start_after']=wrong_after;env['nonce']=base64.b64encode(new_nonce).decode();env['ciphertext']=base64.b64encode(AESGCM(args['encryption_key']).encrypt(new_nonce,plain,_aad(args['source_binding'],env['archive_binding'],args['replica_id'],wrong_after))).decode();p.write_bytes(_canonical(env).encode())
    with pytest.raises(QueueUnavailable,match='authentication'):verify_encrypted_replica(rep,**args)


def test_encrypted_replica_multisegment_source_independent_restore(queue):
    from test_heavy_graph_archive import open_archive, setup

    from assistx.heavy_graph_replica import replicate_archive
    i,d,s,root=setup(queue);a0=open_archive(s,root);a0.tick()
    for n in range(20):
        t=queue.submit('a','encrypted-many'+str(n),'query');queue.cancel('a',t['task_id'])
    i.tick(queue)
    while d.pending(limit=1):d.tick(lambda b,_:s.accept(b),limit=1)
    a=open_archive(s,root);assert [a.tick()['cursor'],a.tick()['cursor'],a.tick()['cursor']]==[19,35,43]
    r=reader(a,s);rep=root.parent/'encrypted-many';rep.mkdir(mode=0o755);ek=b'h'*32;rid='encrypted-many'
    auth=lambda *_:True
    result=replicate_encrypted_archive(r,rep,replica_id=rid,encryption_key=ek,authorize=auth)
    assert result['receipt']['payload']['segments']==4 and result['new_segments']==4
    assert validate_encrypted_replica_receipt(result['receipt'],rep,source_binding=r.source_binding,source_key=r.source_key,key=r.key,cursor=r.cursor,head=r.head,replica_id=rid,encryption_key=ek,authorize=auth)['status']=='verified'
    r.root.rename(r.root.with_suffix('.offline'));s.path.rename(root.parent/'staging.offline.db')
    imported=import_encrypted_replica(rep,root.parent/'encrypted-many-imported',source_binding=r.source_binding,source_key=r.source_key,key=r.key,cursor=r.cursor,head=r.head,replica_id=rid,encryption_key=ek,authorize=auth,authorize_import=auth)
    assert restore_archive(imported,root.parent/'encrypted-many-restored.db',authorize=auth)['cursor']==43


def test_encrypted_segment_receipt_is_exact_and_fresh(queue):
    from assistx.heavy_graph_archive import ZERO
    from assistx.heavy_graph_encrypted_replica import (
        replicate_encrypted_archive_segment,
        validate_encrypted_replica_segment_receipt,
    )
    _,r,rep,_=prepare(queue);ek=b'j'*32;rid='segment-receipt';auth=lambda *_:True
    result=replicate_encrypted_archive_segment(r,rep,after=0,previous=ZERO,replica_id=rid,encryption_key=ek,authorize=auth)
    args=dict(source_binding=r.source_binding,source_key=r.source_key,key=r.key,after=0,previous=ZERO,through=result['through'],digest=result['digest'],replica_id=rid,encryption_key=ek,authorize=auth)
    assert validate_encrypted_replica_segment_receipt(result['receipt'],rep,**args)['status']=='verified'
    with pytest.raises(QueueUnavailable):validate_encrypted_replica_segment_receipt(result['receipt'],rep,**dict(args,after=1))
    p=next(rep.iterdir());raw=p.read_bytes();p.write_bytes(raw[:-4]+b'xxxx')
    with pytest.raises(QueueUnavailable):validate_encrypted_replica_segment_receipt(result['receipt'],rep,**args)
    p.write_bytes(raw)
    assert validate_encrypted_replica_segment_receipt(result['receipt'],rep,**args)['status']=='verified'



def test_encrypted_import_resumes_after_interrupted_segment_publication(queue,monkeypatch):
    import sqlite3
    import assistx.heavy_graph_encrypted_replica as replica_module

    _,r,rep,args=prepare(queue)
    replicate_encrypted_archive(
        r,rep,replica_id=args['replica_id'],
        encryption_key=args['encryption_key'],authorize=args['authorize'],
    )
    destination=rep.parent/'encrypted-import-resume'
    original_walk=replica_module._walk
    calls={'count':0}

    def interrupt_import(*walk_args,**walk_kwargs):
        calls['count']+=1
        for item in original_walk(*walk_args,**walk_kwargs):
            yield item
            if calls['count']==2:
                raise RuntimeError('simulated process interruption after segment publication')

    monkeypatch.setattr(replica_module,'_walk',interrupt_import)
    with pytest.raises(RuntimeError,match='simulated process interruption'):
        import_encrypted_replica(
            rep,destination,authorize_import=lambda *_:True,**args,
        )
    assert list(destination.glob('segment-*.json'))
    with sqlite3.connect(destination/'catalog.db') as connection:
        assert connection.execute('SELECT count(*) FROM archive_segment').fetchone()[0]==0
        assert connection.execute('SELECT count(*) FROM archive_checkpoint').fetchone()[0]==0

    monkeypatch.setattr(replica_module,'_walk',original_walk)
    imported=import_encrypted_replica(
        rep,destination,authorize_import=lambda *_:True,**args,
    )
    assert imported.cursor==r.cursor and imported.audit()['status']=='verified'


def test_encrypted_replica_recovers_interrupted_temporary_write(queue,monkeypatch):
    import assistx.heavy_graph_encrypted_replica as replica_module

    _,r,rep,args=prepare(queue)
    original_write=replica_module.os.write
    state={'writes':0}

    def interrupted_write(fd,data):
        state['writes']+=1
        if state['writes']==1:
            return original_write(fd,data[:max(1,len(data)//3)])
        if state['writes']==2:
            raise OSError('simulated process interruption during pending write')
        return original_write(fd,data)

    monkeypatch.setattr(replica_module.os,'write',interrupted_write)
    with pytest.raises(OSError,match='simulated process interruption'):
        replicate_encrypted_archive(
            r,rep,replica_id=args['replica_id'],
            encryption_key=args['encryption_key'],authorize=args['authorize'],
        )
    final=rep/'segment-00000000000000000000.json'
    pending=rep/'.segment-00000000000000000000.json.pending'
    assert pending.is_file() and not final.exists()

    monkeypatch.setattr(replica_module.os,'write',original_write)
    result=replicate_encrypted_archive(
        r,rep,replica_id=args['replica_id'],
        encryption_key=args['encryption_key'],authorize=args['authorize'],
    )
    assert result['new_segments']==1
    assert final.is_file() and not pending.exists()
    assert verify_encrypted_replica(rep,**args)['payload']['segments']==1


def test_encrypted_replica_recovers_after_atomic_rename_before_directory_fsync(queue,monkeypatch):
    import assistx.heavy_graph_encrypted_replica as replica_module

    _,r,rep,args=prepare(queue)
    original_rename=replica_module._rename_noreplace
    pending=rep/'.segment-00000000000000000000.json.pending'
    final=rep/'segment-00000000000000000000.json'

    def interrupt_after_rename(*rename_args,**rename_kwargs):
        original_rename(*rename_args,**rename_kwargs)
        raise RuntimeError('simulated interruption after atomic rename')

    monkeypatch.setattr(replica_module,'_rename_noreplace',interrupt_after_rename)
    with pytest.raises(RuntimeError,match='after atomic rename'):
        replicate_encrypted_archive(
            r,rep,replica_id=args['replica_id'],
            encryption_key=args['encryption_key'],authorize=args['authorize'],
        )
    assert final.is_file() and not pending.exists()
    published=final.read_bytes()
    assert verify_encrypted_replica(rep,**args)['payload']['segments']==1

    monkeypatch.setattr(replica_module,'_rename_noreplace',original_rename)
    result=replicate_encrypted_archive(
        r,rep,replica_id=args['replica_id'],
        encryption_key=args['encryption_key'],authorize=args['authorize'],
    )
    assert result['new_segments']==0
    assert final.read_bytes()==published
    assert not pending.exists()
    assert verify_encrypted_replica(rep,**args)['payload']['segments']==1


def test_encrypted_replica_sigkill_after_pending_fsync_resumes(queue,tmp_path):
    import os
    import signal
    import subprocess
    import sys
    import time

    from assistx.heavy_graph_archive import ZERO
    from assistx.heavy_graph_delivery import _canonical, _mac
    from assistx.heavy_graph_replica import _policy

    _,r,rep,args=prepare(queue)
    segment_stream=r.segments(after=0,previous=ZERO)
    try:
        batches=next(segment_stream)
    finally:
        segment_stream.close()
    payload=r._payload(0,ZERO,batches)
    raw=_canonical({'payload':payload,'mac':_mac(r.key,'heavy-archive-segment.v1',payload)}).encode()
    raw_path=tmp_path/'segment-payload.json'
    raw_path.write_bytes(raw)
    archive_binding=_policy(r.source_binding,r.source_key,r.key,r.cursor,r.head,args['replica_id'])
    marker=tmp_path/'pending-fsynced.ready'
    child=r"""
import sys
import time
from pathlib import Path
import assistx.heavy_graph_encrypted_replica as module

replica=Path(sys.argv[1])
raw=Path(sys.argv[2]).read_bytes()
source_binding=sys.argv[3]
archive_binding=sys.argv[4]
replica_id=sys.argv[5]
encryption_key=bytes.fromhex(sys.argv[6])
marker=Path(sys.argv[7])

def pause_before_atomic_rename(*args,**kwargs):
    marker.write_text('pending-fsynced',encoding='ascii')
    while True:
        time.sleep(1)

module._rename_noreplace=pause_before_atomic_rename
with module._directory(replica) as fd:
    module._publish_encrypted(
        fd,'segment-00000000000000000000.json',raw,
        source_binding=source_binding,archive_binding=archive_binding,
        replica_id=replica_id,encryption_key=encryption_key,after=0,
    )
"""
    process=subprocess.Popen(
        [
            sys.executable,'-c',child,str(rep),str(raw_path),
            r.source_binding,archive_binding,args['replica_id'],
            args['encryption_key'].hex(),str(marker),
        ],
        stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,
    )
    deadline=time.monotonic()+30
    while not marker.is_file():
        if process.poll() is not None:
            stdout,stderr=process.communicate()
            raise AssertionError(f'child exited before pending fsync: {stdout} {stderr}')
        if time.monotonic()>=deadline:
            process.kill()
            stdout,stderr=process.communicate()
            raise AssertionError(f'timed out waiting for pending fsync: {stdout} {stderr}')
        time.sleep(0.05)
    os.kill(process.pid,signal.SIGKILL)
    returncode=process.wait(timeout=10)
    stdout,stderr=process.communicate()
    assert returncode==-signal.SIGKILL,(stdout,stderr)

    final=rep/'segment-00000000000000000000.json'
    pending=rep/'.segment-00000000000000000000.json.pending'
    assert pending.is_file() and not final.exists()
    result=replicate_encrypted_archive(
        r,rep,replica_id=args['replica_id'],
        encryption_key=args['encryption_key'],authorize=args['authorize'],
    )
    assert result['new_segments']==1
    assert final.is_file() and not pending.exists()
    assert verify_encrypted_replica(rep,**args)['payload']['segments']==1



def test_encrypted_replica_verifies_and_cleans_stale_pending_ciphertext(queue):
    _,r,rep,args=prepare(queue)
    replicate_encrypted_archive(
        r,rep,replica_id=args['replica_id'],
        encryption_key=args['encryption_key'],authorize=args['authorize'],
    )
    pending=rep/'.segment-00000000000000000000.json.pending'
    pending.write_bytes(b'stale incomplete ciphertext')
    pending.chmod(0o600)

    assert verify_encrypted_replica(rep,**args)['payload']['segments']==1
    result=replicate_encrypted_archive(
        r,rep,replica_id=args['replica_id'],
        encryption_key=args['encryption_key'],authorize=args['authorize'],
    )
    assert result['new_segments']==0
    assert not pending.exists()


def test_atomic_no_replace_rename_preserves_existing_destination(tmp_path):
    import os

    from assistx.heavy_graph_encrypted_replica import _rename_noreplace

    root=tmp_path/'rename-no-replace'
    root.mkdir()
    (root/'source').write_bytes(b'new payload')
    (root/'destination').write_bytes(b'original payload')
    directory=os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:
        with pytest.raises(FileExistsError):
            _rename_noreplace(directory,'source','destination')
    finally:
        os.close(directory)
    assert (root/'source').read_bytes()==b'new payload'
    assert (root/'destination').read_bytes()==b'original payload'
