"""AES-256-GCM encrypted archive replicas with local-only key custody.

The NAS receives ciphertext and public routing metadata only. The encryption
key is distinct from the archive MAC and transport keys and is never written
by this module. A signed readback receipt is evidence, never a deletion grant.
"""
import base64
import ctypes
import errno
import fcntl
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import stat
import tempfile
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .heavy_graph_archive import MAX_BYTES, ZERO
from .heavy_graph_delivery import _canonical, _mac, _open
from .heavy_graph_replica import _directory, _name, _policy, _validate_segment, _walk
from .heavy_graph_restore import GraphArchiveReader
from .heavy_task_queue import QueueUnavailable

MAX_ENCRYPTED_BYTES=(MAX_BYTES*4//3)+16384
_SCHEMA='heavy-encrypted-replica-segment.v1'
_RECEIPT_SCHEMA='heavy-encrypted-replica-readback.v2'


def _aad(source_binding,archive_binding,replica_id,after):
    return _canonical({'schema':_SCHEMA,'source_binding':source_binding,'archive_binding':archive_binding,'replica_id':replica_id,'start_after':after}).encode()


def _read_encrypted(fd,name,*,source_binding,archive_binding,replica_id,encryption_key,expected_after,stats=None):
    try:f=os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=fd)
    except OSError as exc:raise QueueUnavailable('encrypted replica missing or inaccessible') from exc
    with os.fdopen(f,'rb') as stream:
        st=os.fstat(stream.fileno())
        if not stat.S_ISREG(st.st_mode) or not 0<st.st_size<=MAX_ENCRYPTED_BYTES:raise QueueUnavailable('encrypted replica file bounds')
        raw=stream.read(MAX_ENCRYPTED_BYTES+1)
    if len(raw)>MAX_ENCRYPTED_BYTES:raise QueueUnavailable('encrypted replica file bounds')
    try:
        env=json.loads(raw)
        if not isinstance(env,dict) or set(env)!={'schema','source_binding','archive_binding','replica_id','start_after','nonce','ciphertext'} or _canonical(env).encode()!=raw or env['schema']!=_SCHEMA or env['source_binding']!=source_binding or env['archive_binding']!=archive_binding or env['replica_id']!=replica_id or type(env['start_after']) is not int or env['start_after']!=expected_after or not isinstance(env['nonce'],str) or not isinstance(env['ciphertext'],str):raise ValueError('encrypted envelope')
        nonce=base64.b64decode(env['nonce'],validate=True);ciphertext=base64.b64decode(env['ciphertext'],validate=True)
        if len(nonce)!=12 or not 16<=len(ciphertext)<=MAX_BYTES+16:raise ValueError('encrypted envelope bounds')
        plain=AESGCM(encryption_key).decrypt(nonce,ciphertext,_aad(source_binding,archive_binding,replica_id,env['start_after']))
        if len(plain)>MAX_BYTES:raise ValueError('plaintext bounds')
    except Exception as exc:
        if isinstance(exc,QueueUnavailable):raise
        raise QueueUnavailable('encrypted replica authentication failed') from exc
    if stats is not None:stats[0]+=len(raw);stats[1]+=len(ciphertext)
    return plain


def _pending_name(name):
    return f'.{name}.pending'


def _write_all(fd,raw):
    view=memoryview(raw)
    while view:
        try:
            written=os.write(fd,view)
        except InterruptedError:
            continue
        if written<=0:
            raise OSError('short encrypted replica publication write')
        view=view[written:]


def _locked_pending(fd,name):
    pending=_pending_name(name)
    flags=os.O_RDWR|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_CLOEXEC
    try:
        try:
            handle=os.open(pending,flags|os.O_CREAT|os.O_EXCL,0o600,dir_fd=fd)
        except FileExistsError:
            handle=os.open(pending,flags,dir_fd=fd)
    except OSError as exc:
        raise QueueUnavailable('encrypted replica pending publication unavailable') from exc
    try:
        try:
            fcntl.flock(handle,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES,errno.EAGAIN,errno.EWOULDBLOCK):
                raise QueueUnavailable('encrypted replica publication already in progress') from exc
            raise QueueUnavailable('encrypted replica publication lock unavailable') from exc
        info=os.fstat(handle)
        if (
            not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid()
            or info.st_mode&0o022 or info.st_nlink!=1
            or info.st_size>MAX_ENCRYPTED_BYTES
        ):
            raise QueueUnavailable('encrypted replica pending publication custody invalid')
        return handle
    except BaseException:
        os.close(handle)
        raise


def _discard_pending_if_idle(fd,name):
    pending=_pending_name(name)
    try:
        handle=os.open(pending,os.O_RDWR|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_CLOEXEC,dir_fd=fd)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise QueueUnavailable('encrypted replica pending publication unavailable') from exc
    try:
        try:
            fcntl.flock(handle,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES,errno.EAGAIN,errno.EWOULDBLOCK):
                return
            raise QueueUnavailable('encrypted replica publication lock unavailable') from exc
        info=os.fstat(handle)
        if (
            not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid()
            or info.st_mode&0o022 or info.st_nlink!=1
            or info.st_size>MAX_ENCRYPTED_BYTES
        ):
            raise QueueUnavailable('encrypted replica pending publication custody invalid')
        os.unlink(pending,dir_fd=fd)
        os.fsync(fd)
    finally:
        os.close(handle)


def _rename_noreplace(fd,source,target):
    """Atomically publish within one directory without replacing an existing name."""
    libc=ctypes.CDLL(None,use_errno=True)
    renameat2=getattr(libc,'renameat2',None)
    if renameat2 is None:
        raise QueueUnavailable('atomic no-replace rename is unavailable')
    renameat2.argtypes=[ctypes.c_int,ctypes.c_char_p,ctypes.c_int,ctypes.c_char_p,ctypes.c_uint]
    renameat2.restype=ctypes.c_int
    result=renameat2(fd,os.fsencode(source),fd,os.fsencode(target),1)
    if result==0:
        return
    error=ctypes.get_errno()
    if error==errno.EEXIST:
        raise FileExistsError(error,os.strerror(error),target)
    raise OSError(error,os.strerror(error),target)


def _publish_encrypted(fd,name,raw,*,source_binding,archive_binding,replica_id,encryption_key,after):
    pending=_pending_name(name)
    try:
        os.stat(name,dir_fd=fd,follow_symlinks=False)
    except FileNotFoundError:
        final_exists=False
    else:
        final_exists=True
    if final_exists:
        existing=_read_encrypted(fd,name,source_binding=source_binding,archive_binding=archive_binding,replica_id=replica_id,encryption_key=encryption_key,expected_after=after)
        if existing!=raw:
            raise QueueUnavailable('existing encrypted replica plaintext differs')
        os.fsync(fd)
        _discard_pending_if_idle(fd,name)
        return False

    handle=_locked_pending(fd,name)
    try:
        info=os.fstat(handle)
        if info.st_nlink!=1:
            raise QueueUnavailable('encrypted replica pending object unexpectedly linked')
        env={'schema':_SCHEMA,'source_binding':source_binding,'archive_binding':archive_binding,'replica_id':replica_id,'start_after':after,'nonce':base64.b64encode(secrets.token_bytes(12)).decode(),'ciphertext':''}
        nonce=base64.b64decode(env['nonce'])
        env['ciphertext']=base64.b64encode(AESGCM(encryption_key).encrypt(nonce,raw,_aad(source_binding,archive_binding,replica_id,after))).decode()
        encoded=_canonical(env).encode()
        os.ftruncate(handle,0)
        os.lseek(handle,0,os.SEEK_SET)
        _write_all(handle,encoded)
        os.fsync(handle)
        if _read_encrypted(fd,pending,source_binding=source_binding,archive_binding=archive_binding,replica_id=replica_id,encryption_key=encryption_key,expected_after=after)!=raw:
            raise QueueUnavailable('encrypted replica pending readback mismatch')
        opened=os.fstat(handle)
        named=os.stat(pending,dir_fd=fd,follow_symlinks=False)
        if (opened.st_dev,opened.st_ino)!=(named.st_dev,named.st_ino):
            raise QueueUnavailable('encrypted replica pending object changed')
        try:
            _rename_noreplace(fd,pending,name)
            created=True
        except FileExistsError:
            existing=_read_encrypted(fd,name,source_binding=source_binding,archive_binding=archive_binding,replica_id=replica_id,encryption_key=encryption_key,expected_after=after)
            if existing!=raw:
                raise QueueUnavailable('concurrent encrypted replica plaintext differs')
            created=False
            os.unlink(pending,dir_fd=fd)
        os.fsync(fd)
        return created
    finally:
        os.close(handle)



def verify_encrypted_replica_segment(replica,*,source_binding,source_key,key,after,previous,through,digest,replica_id,encryption_key,authorize):
    if type(after) is not int or after<0 or type(through) is not int or not after<through<=2**63-1 or not isinstance(previous,str) or len(previous)!=64 or any(c not in '0123456789abcdef' for c in previous) or (after==0)!=(previous==ZERO) or not isinstance(digest,str) or len(digest)!=64 or any(c not in '0123456789abcdef' for c in digest):raise ValueError('invalid encrypted segment scope')
    binding=_policy(source_binding,source_key,key,through,digest,replica_id)
    if not isinstance(encryption_key,bytes) or len(encryption_key)!=32 or hmac.compare_digest(encryption_key,key) or hmac.compare_digest(encryption_key,source_key):raise ValueError('independent 256-bit encryption key required')
    def check():
        if authorize(source_binding,str(replica),replica_id,through,digest) is not True:raise QueueUnavailable('encrypted segment verification unauthorized')
    check();stats=[0,0]
    with _directory(replica) as fd:
        raw=_read_encrypted(fd,_name(after),source_binding=source_binding,archive_binding=binding,replica_id=replica_id,encryption_key=encryption_key,expected_after=after,stats=stats)
    actual_through,actual_digest=_validate_segment(raw,source_binding=source_binding,source_key=source_key,key=key,binding=binding,after=after,previous=previous,cursor=through)
    if (actual_through,actual_digest)!=(through,digest):raise QueueUnavailable('encrypted replica segment scope mismatch')
    check()
    p={'schema':'heavy-encrypted-replica-segment-readback.v1','archive_binding':binding,'replica_id':replica_id,'destination_sha256':hashlib.sha256(os.fsencode(Path(replica).resolve())).hexdigest(),'start_after':after,'through':through,'previous':previous,'segment_sha256':digest,'encrypted_file_bytes':stats[0],'ciphertext_bytes':stats[1],'plaintext_bytes':len(raw),'encryption':'AES-256-GCM','observed_bytes_verified':True,'retention_authorized':False}
    return {'payload':p,'mac':_mac(key,'heavy-encrypted-replica-segment-readback.v1',p)}


def validate_encrypted_replica_segment_receipt(receipt,replica,*,source_binding,source_key,key,after,previous,through,digest,replica_id,encryption_key,authorize):
    binding=_policy(source_binding,source_key,key,through,digest,replica_id)
    if authorize(source_binding,str(replica),replica_id,through,digest) is not True:raise QueueUnavailable('encrypted segment receipt unauthorized')
    domain='heavy-encrypted-replica-segment-readback.v1';p=_open(key,domain,receipt)
    expected={'schema':domain,'archive_binding':binding,'replica_id':replica_id,'destination_sha256':hashlib.sha256(os.fsencode(Path(replica).resolve())).hexdigest(),'start_after':after,'through':through,'previous':previous,'segment_sha256':digest,'encryption':'AES-256-GCM','observed_bytes_verified':True,'retention_authorized':False}
    sizes=('encrypted_file_bytes','ciphertext_bytes','plaintext_bytes')
    if set(p)!=set(expected)|set(sizes) or any(type(p[k]) is not type(v) or p[k]!=v for k,v in expected.items()) or any(type(p[k]) is not int or p[k]<=0 for k in sizes) or p['encrypted_file_bytes']>MAX_ENCRYPTED_BYTES or p['ciphertext_bytes']>MAX_BYTES+16 or p['plaintext_bytes']>MAX_BYTES or p['ciphertext_bytes']!=p['plaintext_bytes']+16:raise QueueUnavailable('encrypted segment receipt scope mismatch')
    fresh=verify_encrypted_replica_segment(replica,source_binding=source_binding,source_key=source_key,key=key,after=after,previous=previous,through=through,digest=digest,replica_id=replica_id,encryption_key=encryption_key,authorize=authorize)
    if fresh!=receipt:raise QueueUnavailable('encrypted segment receipt readback mismatch')
    return {'status':'verified','after':after,'through':through,'digest':digest,'retention_authorized':False}


def replicate_encrypted_archive_segment(reader,replica,*,after,previous,replica_id,encryption_key,authorize):
    if not isinstance(reader,GraphArchiveReader) or Path(replica).resolve()==reader.root.resolve():raise ValueError('independent encrypted replica required')
    binding=_policy(reader.source_binding,reader.source_key,reader.key,reader.cursor,reader.head,replica_id)
    if not isinstance(encryption_key,bytes) or len(encryption_key)!=32 or hmac.compare_digest(encryption_key,reader.key) or hmac.compare_digest(encryption_key,reader.source_key):raise ValueError('independent 256-bit encryption key required')
    stream=reader.segments(after=after,previous=previous)
    try:batches=next(stream,None)
    finally:stream.close()
    if not batches:raise QueueUnavailable('encrypted archive next segment missing')
    payload=reader._payload(after,previous,batches);raw=_canonical({'payload':payload,'mac':_mac(reader.key,'heavy-archive-segment.v1',payload)}).encode();through=payload['through'];digest=hashlib.sha256(raw).hexdigest()
    if through>reader.cursor:raise QueueUnavailable('encrypted archive segment exceeds pinned anchor')
    reader._check()
    if authorize(reader.source_binding,str(replica),replica_id,through,digest) is not True:raise QueueUnavailable('encrypted segment replication unauthorized')
    with _directory(replica) as fd:
        written=_publish_encrypted(fd,_name(after),raw,source_binding=reader.source_binding,archive_binding=binding,replica_id=replica_id,encryption_key=encryption_key,after=after)
    receipt=verify_encrypted_replica_segment(replica,source_binding=reader.source_binding,source_key=reader.source_key,key=reader.key,after=after,previous=previous,through=through,digest=digest,replica_id=replica_id,encryption_key=encryption_key,authorize=authorize)
    reader._check()
    return {'receipt':receipt,'new_segments':int(written),'through':through,'digest':digest}


def replicate_encrypted_archive(reader,replica,*,replica_id,encryption_key,authorize):
    if not isinstance(reader,GraphArchiveReader) or Path(replica).resolve()==reader.root.resolve():raise ValueError('independent encrypted replica required')
    if not isinstance(encryption_key,bytes) or len(encryption_key)!=32 or hmac.compare_digest(encryption_key,reader.key) or hmac.compare_digest(encryption_key,reader.source_key):raise ValueError('independent 256-bit encryption key required')
    binding=_policy(reader.source_binding,reader.source_key,reader.key,reader.cursor,reader.head,replica_id)
    def check():
        reader._check()
        if authorize(reader.source_binding,str(replica),replica_id,reader.cursor,reader.head) is not True:raise QueueUnavailable('encrypted replication not authorized')
    check();reader.audit();count=written=0;after=0;previous=ZERO
    with _directory(replica) as fd:
        for batches in reader.segments():
            check();payload=reader._payload(after,previous,batches);raw=_canonical({'payload':payload,'mac':_mac(reader.key,'heavy-archive-segment.v1',payload)}).encode()
            written+=int(_publish_encrypted(fd,_name(after),raw,source_binding=reader.source_binding,archive_binding=binding,replica_id=replica_id,encryption_key=encryption_key,after=after));count+=1;after=payload['through'];previous=hashlib.sha256(raw).hexdigest()
    receipt=verify_encrypted_replica(replica,source_binding=reader.source_binding,source_key=reader.source_key,key=reader.key,cursor=reader.cursor,head=reader.head,replica_id=replica_id,encryption_key=encryption_key,authorize=authorize)
    if receipt['payload']['segments']!=count:raise QueueUnavailable('encrypted replica segment count mismatch')
    return {'receipt':receipt,'new_segments':written}


def verify_encrypted_replica(replica,*,source_binding,source_key,key,cursor,head,replica_id,encryption_key,authorize):
    binding=_policy(source_binding,source_key,key,cursor,head,replica_id)
    if not isinstance(encryption_key,bytes) or len(encryption_key)!=32 or hmac.compare_digest(encryption_key,key) or hmac.compare_digest(encryption_key,source_key):raise ValueError('independent 256-bit encryption key required')
    def check():
        if authorize(source_binding,str(replica),replica_id,cursor,head) is not True:raise QueueUnavailable('encrypted replica verification unauthorized')
    check();stats=[0,0];plain_bytes=0;count=0
    def read(fd,name,after):return _read_encrypted(fd,name,source_binding=source_binding,archive_binding=binding,replica_id=replica_id,encryption_key=encryption_key,expected_after=after,stats=stats)
    with _directory(replica) as fd:
        for _,_,_,_,raw in _walk(fd,source_binding=source_binding,source_key=source_key,key=key,cursor=cursor,head=head,replica_id=replica_id,check=check,read_segment=read,allow_pending=True):count+=1;plain_bytes+=len(raw)
    p={'schema':_RECEIPT_SCHEMA,'archive_binding':binding,'replica_id':replica_id,'destination_sha256':hashlib.sha256(os.fsencode(Path(replica).resolve())).hexdigest(),'cursor':cursor,'head':head,'segments':count,'encrypted_file_bytes':stats[0],'ciphertext_bytes':stats[1],'plaintext_bytes':plain_bytes,'encryption':'AES-256-GCM','observed_bytes_verified':True,'retention_authorized':False}
    check()
    return {'payload':p,'mac':_mac(key,_RECEIPT_SCHEMA,p)}


def validate_encrypted_replica_receipt(receipt,replica,*,source_binding,source_key,key,cursor,head,replica_id,encryption_key,authorize):
    binding=_policy(source_binding,source_key,key,cursor,head,replica_id)
    if authorize(source_binding,str(replica),replica_id,cursor,head) is not True:raise QueueUnavailable('encrypted replica receipt unauthorized')
    p=_open(key,_RECEIPT_SCHEMA,receipt)
    expected={'schema':_RECEIPT_SCHEMA,'archive_binding':binding,'replica_id':replica_id,'destination_sha256':hashlib.sha256(os.fsencode(Path(replica).resolve())).hexdigest(),'cursor':cursor,'head':head,'encryption':'AES-256-GCM','observed_bytes_verified':True,'retention_authorized':False}
    if set(p)!=set(expected)|{'segments','encrypted_file_bytes','ciphertext_bytes','plaintext_bytes'} or any(type(p[k]) is not type(v) or p[k]!=v for k,v in expected.items()) or any(type(p[k]) is not int or p[k]<0 for k in ('segments','encrypted_file_bytes','ciphertext_bytes','plaintext_bytes')) or p['segments']>cursor or p['encrypted_file_bytes']>p['segments']*MAX_ENCRYPTED_BYTES or p['ciphertext_bytes']>p['segments']*(MAX_BYTES+16) or p['plaintext_bytes']>p['segments']*MAX_BYTES or (cursor==0)!=(p['segments']==0) or (cursor==0)!=(p['encrypted_file_bytes']==0) or (cursor==0)!=(p['ciphertext_bytes']==0) or (cursor==0)!=(p['plaintext_bytes']==0):raise QueueUnavailable('encrypted replica receipt scope mismatch')
    fresh=verify_encrypted_replica(replica,source_binding=source_binding,source_key=source_key,key=key,cursor=cursor,head=head,replica_id=replica_id,encryption_key=encryption_key,authorize=authorize)
    if fresh!=receipt:raise QueueUnavailable('encrypted replica fresh readback mismatch')
    return {'status':'verified','cursor':cursor,'head':head,'retention_authorized':False}


def import_encrypted_replica(replica,destination,*,source_binding,source_key,key,cursor,head,replica_id,encryption_key,authorize,authorize_import):
    """Import ciphertext into a private local archive, resuming exact partial imports.

    Segment files are published atomically before their SQLite catalog rows.
    A crash therefore leaves either a verified orphan file or a committed row;
    retry verifies and reuses exact bytes. It never overwrites a differing file.
    """
    dest=Path(destination)
    if authorize_import(source_binding,str(dest),cursor,head) is not True:
        raise QueueUnavailable('encrypted replica import unauthorized')
    verified=verify_encrypted_replica(
        replica,source_binding=source_binding,source_key=source_key,key=key,
        cursor=cursor,head=head,replica_id=replica_id,
        encryption_key=encryption_key,authorize=authorize,
    )
    binding=_policy(source_binding,source_key,key,cursor,head,replica_id)
    if not dest.is_absolute() or dest.resolve()==Path(replica).resolve():
        raise ValueError('independent local import destination required')
    if dest.exists():
        info=dest.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid!=os.geteuid() or info.st_mode&0o077:
            raise QueueUnavailable('encrypted import destination custody invalid')
    else:
        dest.mkdir(mode=0o700,exist_ok=False)
    path=dest/'catalog.db'
    if not path.exists():
        fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
        os.close(fd)
    else:
        info=path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_mode&0o077 or info.st_nlink!=1:
            raise QueueUnavailable('encrypted import catalog custody invalid')
    c=sqlite3.connect(path,timeout=3,isolation_level=None)
    c.row_factory=sqlite3.Row
    expected_segments=verified['payload']['segments']
    def check():
        if authorize(source_binding,str(replica),replica_id,cursor,head) is not True:
            raise QueueUnavailable('encrypted replica import authorization revoked')
        if authorize_import(source_binding,str(dest),cursor,head) is not True:
            raise QueueUnavailable('encrypted replica import authorization revoked')
    def read(fd,name,after):
        return _read_encrypted(
            fd,name,source_binding=source_binding,archive_binding=binding,
            replica_id=replica_id,encryption_key=encryption_key,
            expected_after=after,
        )
    def publish_imported(fd,name,raw):
        try:
            existing=os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=fd)
        except FileNotFoundError:
            existing=None
        if existing is not None:
            with os.fdopen(existing,'rb') as stream:
                info=os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_mode&0o077 or info.st_nlink!=1 or info.st_size!=len(raw):
                    raise QueueUnavailable('existing imported segment custody invalid')
                if stream.read(len(raw)+1)!=raw:
                    raise QueueUnavailable('existing imported segment bytes differ')
            return False
        temporary_fd,temporary=tempfile.mkstemp(prefix='.encrypted-import-',dir=dest.parent)
        try:
            os.fchmod(temporary_fd,0o600)
            with os.fdopen(temporary_fd,'wb') as stream:
                stream.write(raw);stream.flush();os.fsync(stream.fileno())
            try:
                os.link(temporary,name,dst_dir_fd=fd,follow_symlinks=False)
            except FileExistsError:
                return publish_imported(fd,name,raw)
            os.fsync(fd)
            return True
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    try:
        c.execute('PRAGMA synchronous=FULL')
        if c.execute('PRAGMA integrity_check').fetchone()[0]!='ok':
            raise QueueUnavailable('encrypted import catalog integrity')
        existing={r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        if not existing:
            c.execute('CREATE TABLE archive_checkpoint(id INTEGER PRIMARY KEY CHECK(id=1),binding TEXT NOT NULL,cursor INTEGER NOT NULL,head TEXT NOT NULL,segments INTEGER NOT NULL)')
            c.execute('CREATE TABLE archive_segment(start_after INTEGER PRIMARY KEY,through INTEGER NOT NULL UNIQUE,digest TEXT NOT NULL UNIQUE,previous TEXT NOT NULL)')
        elif existing!={'archive_checkpoint','archive_segment'}:
            raise QueueUnavailable('unrelated encrypted import catalog')
        checkpoint=c.execute('SELECT * FROM archive_checkpoint WHERE id=1').fetchone()
        segment_rows=c.execute('SELECT count(*) FROM archive_segment').fetchone()[0]
        if checkpoint is None:
            if segment_rows:
                raise QueueUnavailable('encrypted import catalog has rows without checkpoint')
        elif (
            tuple(checkpoint)!=(1,binding,cursor,head,expected_segments)
            or segment_rows!=expected_segments
        ):
            raise QueueUnavailable('encrypted import checkpoint conflicts with requested anchor')
        c.execute('BEGIN IMMEDIATE')
        count=0
        expected_names={'catalog.db'}
        with _directory(replica) as src,_directory(dest) as dst:
            for after,through,digest,previous,raw in _walk(
                src,source_binding=source_binding,source_key=source_key,key=key,
                cursor=cursor,head=head,replica_id=replica_id,check=check,
                read_segment=read,allow_pending=True,
            ):
                publish_imported(dst,_name(after),raw)
                expected_names.add(_name(after))
                old=c.execute(
                    'SELECT through,digest,previous FROM archive_segment WHERE start_after=?',
                    (after,),
                ).fetchone()
                expected=(through,digest,previous)
                if old is not None and tuple(old)!=expected:
                    raise QueueUnavailable('encrypted import segment catalog conflict')
                if old is None:
                    c.execute('INSERT INTO archive_segment VALUES(?,?,?,?)',(after,through,digest,previous))
                count+=1
            os.fsync(dst)
        if count!=expected_segments or c.execute('SELECT count(*) FROM archive_segment').fetchone()[0]!=expected_segments:
            raise QueueUnavailable('encrypted import segment count mismatch')
        if checkpoint is None:
            c.execute('INSERT INTO archive_checkpoint VALUES(1,?,?,?,?)',(binding,cursor,head,count))
        check()
        c.commit()
    except BaseException:
        c.rollback()
        raise
    finally:
        c.close()
    if set(os.listdir(dest))!=expected_names:
        raise QueueUnavailable('encrypted import destination has unexpected files')
    dirfd=os.open(dest,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:
        os.fsync(dirfd)
    finally:
        os.close(dirfd)
    reader=GraphArchiveReader(
        dest,source_binding=source_binding,source_key=source_key,key=key,
        authorize=lambda _:authorize_import(source_binding,str(dest),cursor,head) is True,
        expected_cursor=cursor,expected_head=head,
    )
    reader.audit()
    return reader