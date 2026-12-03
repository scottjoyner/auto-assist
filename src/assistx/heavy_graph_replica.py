"""Copy sealed segments to a separately authorized, untrusted byte store.

No SQLite writes on the replica mount and no key material on that mount.
Authentication is not encryption: only non-sensitive or separately approved
content may be copied. A readback receipt proves observed bytes, not hardware
failure independence or power-loss durability. No retention grant is issued.
"""
import hashlib
import hmac
import json
import os
import re
import sqlite3
import stat
from contextlib import contextmanager
from pathlib import Path

from .heavy_graph_archive import MAX_BATCHES, MAX_BYTES, ZERO
from .heavy_graph_delivery import _canonical, _mac, _open
from .heavy_graph_inbox import ExecutionProjectionInbox
from .heavy_graph_restore import GraphArchiveReader
from .heavy_task_queue import QueueUnavailable

_HEX=re.compile(r'[0-9a-f]{64}\Z')

@contextmanager
def _directory(path):
    p=Path(path)
    if not p.is_absolute():raise ValueError('absolute replica directory required')
    fd=os.open(p,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:yield fd
    finally:os.close(fd)

def _name(after):return f'segment-{after:020d}.json'

def _read(fd,name):
    with os.fdopen(os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=fd),'rb') as f:
        st=os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or not 0<st.st_size<=MAX_BYTES:raise QueueUnavailable('replica file bounds')
        raw=f.read(MAX_BYTES+1)
    if len(raw)>MAX_BYTES:raise QueueUnavailable('replica file bounds')
    return raw

def _publish(fd,name,raw):
    # Never replace an existing object. A partial write is retained for explicit
    # operator reconciliation; it can never be mistaken for an exact replay.
    try:f=os.open(name,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=fd)
    except FileExistsError:
        if _read(fd,name)!=raw:raise QueueUnavailable('replica existing bytes differ')
        return False
    with os.fdopen(f,'wb') as out:
        out.write(raw);out.flush();os.fsync(out.fileno())
    if _read(fd,name)!=raw:raise QueueUnavailable('replica write readback mismatch')
    return True

def _policy(source_binding,source_key,key,cursor,head,replica_id):
    if not isinstance(source_binding,str) or not _HEX.fullmatch(source_binding) or not isinstance(source_key,bytes) or len(source_key)<32 or not isinstance(key,bytes) or len(key)<32 or hmac.compare_digest(key,source_key) or type(cursor) is not int or not 0<=cursor<=2**63-1 or not isinstance(head,str) or not _HEX.fullmatch(head) or (cursor==0)!=(head==ZERO) or not isinstance(replica_id,str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}',replica_id):raise ValueError('invalid replica policy')
    return _mac(key,'heavy-archive-binding.v1',{'source':source_binding})

def _validate_segment(raw,*,source_binding,source_key,key,binding,after,previous,cursor):
    try:
        env=json.loads(raw);p=env['payload']
        if len(raw)>MAX_BYTES or set(env)!={'payload','mac'} or _canonical(env).encode()!=raw or not isinstance(p,dict) or not isinstance(env['mac'],str) or not hmac.compare_digest(env['mac'],_mac(key,'heavy-archive-segment.v1',p)) or set(p)!={'schema','binding','after','through','previous','batches'} or p['schema']!='heavy-archive-segment.v1' or p['binding']!=binding or type(p['after']) is not int or p['after']!=after or p['previous']!=previous or not isinstance(p['batches'],list) or not 1<=len(p['batches'])<=MAX_BATCHES:raise ValueError('segment')
        n=after
        for batch in p['batches']:
            q=_open(source_key,'heavy-graph-batch.v1',batch)
            if set(q)!={'binding','after','through','events'} or q['binding']!=source_binding or type(q['after']) is not int or q['after']!=n or type(q['through']) is not int or not isinstance(q['events'],list) or not 1<=len(q['events'])<=100 or q['through']!=n+len(q['events']):raise ValueError('batch')
            for event in q['events']:ExecutionProjectionInbox._event(event)
            if len({e['event_id'] for e in q['events']})!=len(q['events']):raise ValueError('duplicate event')
            n=q['through']
        if type(p['through']) is not int or p['through']!=n or not after<n<=cursor:raise ValueError('range')
        return n,hashlib.sha256(raw).hexdigest()
    except (ValueError,KeyError,TypeError,UnicodeError,RecursionError) as exc:raise QueueUnavailable('replica segment integrity') from exc


def _validate_pending_entries(fd,expected_names):
    """Allow only owner-private publication remnants paired with a final segment."""
    for entry in os.listdir(fd):
        if entry in expected_names:
            continue
        if not entry.startswith('.') or not entry.endswith('.pending') or entry[1:-8] not in expected_names:
            raise QueueUnavailable('replica contains missing or unexpected segment files')
        try:
            info=os.stat(entry,dir_fd=fd,follow_symlinks=False)
        except OSError as exc:
            raise QueueUnavailable('replica pending publication changed') from exc
        if (
            not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid()
            or stat.S_IMODE(info.st_mode)!=0o600 or info.st_nlink not in (1,2)
            or info.st_size>MAX_BYTES*2
        ):
            raise QueueUnavailable('replica pending publication custody invalid')
        if info.st_nlink==2:
            final=os.stat(entry[1:-8],dir_fd=fd,follow_symlinks=False)
            if (info.st_dev,info.st_ino)!=(final.st_dev,final.st_ino):
                raise QueueUnavailable('replica pending publication link mismatch')


def _walk(fd,*,source_binding,source_key,key,cursor,head,replica_id,check,read_segment=None,allow_pending=False):
    binding=_policy(source_binding,source_key,key,cursor,head,replica_id);after=0;previous=ZERO;expected_names=set()
    while after<cursor:
        check();name=_name(after);expected_names.add(name);raw=_read(fd,name) if read_segment is None else read_segment(fd,name,after)
        through,digest=_validate_segment(raw,source_binding=source_binding,source_key=source_key,key=key,binding=binding,after=after,previous=previous,cursor=cursor)
        check();yield after,through,digest,previous,raw
        after=through;previous=digest
    if (after,previous)!=(cursor,head):raise QueueUnavailable('replica trusted head mismatch')
    if allow_pending:
        _validate_pending_entries(fd,expected_names)
    elif set(os.listdir(fd))!=expected_names:
        raise QueueUnavailable('replica contains missing or unexpected segment files')
    check()

def replicate_archive(reader,replica,*,replica_id,authorize):
    if not isinstance(reader,GraphArchiveReader) or Path(replica).resolve()==reader.root.resolve():raise ValueError('independent replica required')
    args=dict(source_binding=reader.source_binding,source_key=reader.source_key,key=reader.key,cursor=reader.cursor,head=reader.head,replica_id=replica_id)
    _policy(**args)
    def check():
        reader._check()
        if authorize(reader.source_binding,str(replica),replica_id,reader.cursor,reader.head) is not True:raise QueueUnavailable('replication not authorized')
    check();reader.audit();count=0;written=0;after=0;previous=ZERO
    with _directory(replica) as fd:
        for batches in reader.segments():
            check();p=reader._payload(after,previous,batches);raw=_canonical({'payload':p,'mac':_mac(reader.key,'heavy-archive-segment.v1',p)}).encode()
            written+=int(_publish(fd,_name(after),raw));count+=1;after=p['through'];previous=hashlib.sha256(raw).hexdigest()
    result=verify_replica(replica,authorize=authorize,**args)
    if result['payload']['segments']!=count:raise QueueUnavailable('replica segment count mismatch')
    return {'receipt':result,'new_segments':written}

def verify_replica(replica,*,source_binding,source_key,key,cursor,head,replica_id,authorize):
    args=dict(source_binding=source_binding,source_key=source_key,key=key,cursor=cursor,head=head,replica_id=replica_id)
    binding=_policy(**args)
    def check():
        if authorize(source_binding,str(replica),replica_id,cursor,head) is not True:raise QueueUnavailable('replica verification unauthorized')
    count=size=0
    with _directory(replica) as fd:
        for _,_,_,_,raw in _walk(fd,check=check,**args):count+=1;size+=len(raw)
    p={'schema':'heavy-replica-readback.v2','archive_binding':binding,'replica_id':replica_id,'destination_sha256':hashlib.sha256(os.fsencode(Path(replica).resolve())).hexdigest(),'cursor':cursor,'head':head,'segments':count,'bytes':size,'observed_bytes_verified':True,'retention_authorized':False}
    check();return {'payload':p,'mac':_mac(key,'heavy-replica-readback.v2',p)}

def validate_replica_receipt(receipt,replica,*,source_binding,source_key,key,cursor,head,replica_id,authorize):
    """Check exact destination, pinned anchor and fresh observed replica bytes.

    A valid receipt is evidence only, never authorization to delete data.
    """
    args=dict(source_binding=source_binding,source_key=source_key,key=key,cursor=cursor,head=head,replica_id=replica_id)
    binding=_policy(**args)
    if authorize(source_binding,str(replica),replica_id,cursor,head) is not True:raise QueueUnavailable('replica receipt unauthorized')
    p=_open(key,'heavy-replica-readback.v2',receipt)
    expected={'schema':'heavy-replica-readback.v2','archive_binding':binding,'replica_id':replica_id,'destination_sha256':hashlib.sha256(os.fsencode(Path(replica).resolve())).hexdigest(),'cursor':cursor,'head':head,'observed_bytes_verified':True,'retention_authorized':False}
    if set(p)!=set(expected)|{'segments','bytes'} or any(type(p[k]) is not type(v) or p[k]!=v for k,v in expected.items()) or any(type(p[k]) is not int or p[k]<0 for k in ('segments','bytes')) or not 0<=p['segments']<=cursor or not 0<=p['bytes']<=p['segments']*MAX_BYTES or (cursor==0)!=(p['segments']==0) or (cursor==0)!=(p['bytes']==0):raise QueueUnavailable('replica receipt scope mismatch')
    fresh=verify_replica(replica,authorize=authorize,**args)
    if fresh!=receipt:raise QueueUnavailable('replica receipt readback mismatch')
    return {'status':'verified','cursor':cursor,'head':head,'retention_authorized':False}

def import_replica(replica,destination,*,source_binding,source_key,key,cursor,head,replica_id,authorize,authorize_import):
    """Rebuild a private local catalog from verified replica bytes, no source DB."""
    args=dict(source_binding=source_binding,source_key=source_key,key=key,cursor=cursor,head=head,replica_id=replica_id);binding=_policy(**args)
    dest=Path(destination)
    if not dest.is_absolute() or dest.resolve()==Path(replica).resolve():raise ValueError('independent local destination required')
    def check():
        if authorize(source_binding,str(replica),replica_id,cursor,head) is not True or authorize_import(source_binding,str(dest),cursor,head) is not True:raise QueueUnavailable('replica import unauthorized')
    check();verify_replica(replica,authorize=authorize,**args);check()
    dest.mkdir(mode=0o700,exist_ok=False)
    path=dest/'catalog.db';fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600);os.close(fd)
    c=sqlite3.connect(path)
    try:
        c.execute('PRAGMA synchronous=FULL')
        c.execute('CREATE TABLE archive_checkpoint(id INTEGER PRIMARY KEY CHECK(id=1),binding TEXT NOT NULL,cursor INTEGER NOT NULL,head TEXT NOT NULL,segments INTEGER NOT NULL)')
        c.execute('CREATE TABLE archive_segment(start_after INTEGER PRIMARY KEY,through INTEGER NOT NULL UNIQUE,digest TEXT NOT NULL UNIQUE,previous TEXT NOT NULL)')
        n=0
        with _directory(replica) as source,_directory(dest) as target:
            for after,through,digest,previous,raw in _walk(source,check=check,**args):
                _publish(target,_name(after),raw);c.execute('INSERT INTO archive_segment VALUES(?,?,?,?)',(after,through,digest,previous));n+=1
            os.fsync(target)
        check();c.execute('INSERT INTO archive_checkpoint VALUES(1,?,?,?,?)',(binding,cursor,head,n));c.commit()
    except BaseException:c.rollback();raise
    finally:c.close()
    reader=GraphArchiveReader(dest,source_binding=source_binding,source_key=source_key,key=key,authorize=lambda _: (check() is None),expected_cursor=cursor,expected_head=head)
    reader.audit();return reader
