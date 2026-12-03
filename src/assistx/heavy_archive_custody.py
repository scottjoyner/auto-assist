"""Read-only loading of separately provisioned archive keys and pinned anchor.

No key generation, rotation, trust-on-first-use, or secret logging. An installer
must retain the anchor digest independently of the archive and custody file.
This is filesystem custody, not protection against the same trusted OS UID.
"""
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import stat
from .heavy_graph_delivery import _canonical,_mac
from .heavy_graph_restore import GraphArchiveReader
from .heavy_task_queue import QueueUnavailable

_HEX=re.compile(r'[0-9a-f]{64}\Z')


def _read(root,name,limit):
    root=Path(root)
    if not root.is_absolute():raise ValueError('absolute custody directory required')
    fd=None
    try:
        fd=os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        s=os.fstat(fd)
        if s.st_uid!=os.geteuid() or s.st_mode&0o077:raise QueueUnavailable('archive key directory custody')
        with os.fdopen(os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=fd),'rb') as f:
            s=os.fstat(f.fileno())
            if not stat.S_ISREG(s.st_mode) or s.st_uid!=os.geteuid() or s.st_mode&0o077 or s.st_nlink!=1 or s.st_size>limit:raise QueueUnavailable('archive key file custody')
            raw=f.read(limit+1)
        if len(raw)>limit:raise QueueUnavailable('archive custody size')
        return raw
    except OSError as exc:raise QueueUnavailable('archive custody unavailable') from exc
    finally:
        if fd is not None:os.close(fd)


def open_custodied_reader(archive_root,custody_root,*,expected_anchor_sha256,source_binding,authorize):
    if not isinstance(expected_anchor_sha256,str) or not _HEX.fullmatch(expected_anchor_sha256) or not isinstance(source_binding,str) or not _HEX.fullmatch(source_binding) or Path(archive_root).resolve()==Path(custody_root).resolve():raise ValueError('invalid independent archive custody policy')
    if authorize(source_binding) is not True:raise QueueUnavailable('archive custody unauthorized')
    source_key=_read(custody_root,'transport.key',32);archive_key=_read(custody_root,'archive.key',32)
    if len(source_key)!=32 or len(archive_key)!=32 or hmac.compare_digest(source_key,archive_key):raise QueueUnavailable('invalid archive key separation')
    raw=_read(custody_root,'anchor.json',4096)
    if not hmac.compare_digest(hashlib.sha256(raw).hexdigest(),expected_anchor_sha256):raise QueueUnavailable('independent anchor digest mismatch')
    try:
        e=json.loads(raw);p=e['payload']
        if not isinstance(e,dict) or set(e)!={'payload','mac'} or not isinstance(p,dict) or set(p)!={'schema','source_binding','cursor','head'} or p['schema']!='heavy-archive-anchor.v1' or p['source_binding']!=source_binding or _canonical(e).encode()!=raw or not isinstance(e['mac'],str) or not hmac.compare_digest(e['mac'],_mac(archive_key,'heavy-archive-anchor.v1',p)):raise ValueError('anchor integrity')
    except (KeyError,ValueError,TypeError,UnicodeError,RecursionError) as exc:raise QueueUnavailable('archive anchor integrity') from exc
    if authorize(source_binding) is not True:raise QueueUnavailable('archive custody unauthorized')
    return GraphArchiveReader(archive_root,source_binding=source_binding,source_key=source_key,key=archive_key,authorize=authorize,expected_cursor=p['cursor'],expected_head=p['head'])
