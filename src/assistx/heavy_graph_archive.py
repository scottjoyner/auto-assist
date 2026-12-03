"""Bounded, append-only archive of committed staging batches.

Segments are sealed before the catalog cursor advances. A crash after the file
is published but before catalog commit leaves a recoverable orphan. No source
rows are removed; this is not a production graph writer or retention grant.
The private directory and keys must be provisioned by the trusted installer.
"""
import hashlib
import re
import hmac
import json
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
from contextlib import contextmanager
from .heavy_graph_delivery import _canonical,_mac
from .heavy_graph_inbox import ExecutionProjectionInbox
from .heavy_graph_staging_sink import ExecutionGraphStagingSink
from .heavy_task_queue import QueueUnavailable

MAX_BATCHES=16
MAX_BYTES=3*1024*1024
ZERO='0'*64

class GraphSegmentArchive:
    def __init__(self,root,*,source,key,authorize):
        self.root=Path(root);self.source=source;self.key=key;self.authorize=authorize
        if not self.root.is_absolute() or not isinstance(source,ExecutionGraphStagingSink) or not isinstance(key,bytes) or len(key)<32 or hmac.compare_digest(key,source.key):raise ValueError('invalid archive policy')
        self.binding=_mac(key,'heavy-archive-binding.v1',{'source':source.binding})
        self.path=self.root/'catalog.db';self._check()
        try:fd=os.open(self.path,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o600);os.close(fd)
        except FileExistsError:pass
        with self._db() as c:
            existing={r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
            if existing and existing!={'archive_checkpoint','archive_segment'}:raise QueueUnavailable('unrelated archive catalog')
            c.execute('CREATE TABLE IF NOT EXISTS archive_checkpoint (id INTEGER PRIMARY KEY CHECK(id=1),binding TEXT NOT NULL,cursor INTEGER NOT NULL,head TEXT NOT NULL,segments INTEGER NOT NULL)')
            c.execute('CREATE TABLE IF NOT EXISTS archive_segment (start_after INTEGER PRIMARY KEY,through INTEGER NOT NULL UNIQUE,digest TEXT NOT NULL UNIQUE,previous TEXT NOT NULL)')
            c.execute('INSERT OR IGNORE INTO archive_checkpoint VALUES(1,?,0,?,0)',(self.binding,ZERO));self._checkpoint(c)
    def _check(self):
        p=self.root.lstat()
        if not stat.S_ISDIR(p.st_mode) or p.st_uid!=os.geteuid() or p.st_mode&0o077 or self.authorize(self.source.binding) is not True:raise QueueUnavailable('archive custody or authority')
        self.source._check()
    @contextmanager
    def _db(self):
        self._check();p=self.path.lstat()
        if not stat.S_ISREG(p.st_mode) or p.st_uid!=os.geteuid() or p.st_mode&0o077 or p.st_nlink!=1:raise QueueUnavailable('archive catalog custody')
        c=sqlite3.connect(self.path,timeout=3,isolation_level=None);c.row_factory=sqlite3.Row
        try:
            c.execute('PRAGMA synchronous=FULL');c.execute('BEGIN IMMEDIATE');yield c;self._check();c.commit()
        except BaseException:c.rollback();raise
        finally:c.close()
    def _checkpoint(self,c):
        r=c.execute('SELECT * FROM archive_checkpoint WHERE id=1').fetchone()
        if r is None or r['binding']!=self.binding or type(r['cursor']) is not int or r['cursor']<0 or type(r['segments']) is not int or not 0<=r['segments']<=r['cursor'] or not isinstance(r['head'],str) or not re.fullmatch(r'[0-9a-f]{64}',r['head']) or (r['cursor']==0)!=(r['segments']==0) or (r['cursor']==0)!=(r['head']==ZERO):raise QueueUnavailable('archive checkpoint mismatch')
        return r
    def _file(self,after):return self.root/f'segment-{after:020d}.json'
    def _read(self,after):
        try:fd=os.open(self._file(after),os.O_RDONLY|os.O_NOFOLLOW)
        except FileNotFoundError:return None
        with os.fdopen(fd,'rb') as f:
            s=os.fstat(f.fileno())
            if not stat.S_ISREG(s.st_mode) or s.st_uid!=os.geteuid() or s.st_mode&0o077 or s.st_size>MAX_BYTES or s.st_nlink!=1:raise QueueUnavailable('segment custody')
            raw=f.read(MAX_BYTES+1)
        try:
            e=json.loads(raw)
            if len(raw)>MAX_BYTES or not isinstance(e,dict) or set(e)!={'payload','mac'} or not isinstance(e['payload'],dict) or not isinstance(e['mac'],str) or _canonical(e).encode()!=raw or not hmac.compare_digest(e['mac'],_mac(self.key,'heavy-archive-segment.v1',e['payload'])):raise ValueError('integrity')
        except (ValueError,TypeError,UnicodeError,RecursionError) as exc:raise QueueUnavailable('segment integrity') from exc
        return e,hashlib.sha256(raw).hexdigest()
    def _source_batches(self,after,*,through=None):
        with self.source._db() as c:
            cp=self.source._checkpoint(c)
            if after<self.source._retention(c)['through']:raise QueueUnavailable('archive source prefix reclaimed')
            if cp['cursor']<after or (through is not None and cp['cursor']<through):raise QueueUnavailable('source checkpoint behind archive')
            rows=c.execute('SELECT mac,CASE WHEN length(CAST(payload AS BLOB))<=131072 THEN payload END payload,through FROM staging_batch WHERE through>? AND through<=? ORDER BY through LIMIT ?',(after,cp['cursor'] if through is None else through,MAX_BATCHES)).fetchall()
            batches=[];cursor=after
            for row in rows:
                try:p=json.loads(row['payload']);mac=row['mac']
                except (ValueError,TypeError,RecursionError) as exc:raise QueueUnavailable('invalid source batch') from exc
                if not isinstance(mac,str) or not re.fullmatch(r'[0-9a-f]{64}',mac):raise QueueUnavailable('invalid source batch MAC')
                if not isinstance(p,dict) or set(p)!={'binding','after','through','events'} or p['binding']!=self.source.binding or type(p['after']) is not int or p['after']!=cursor or type(p['through']) is not int or p['through']!=row['through'] or not isinstance(p['events'],list) or not 1<=len(p['events'])<=100 or p['through']!=cursor+len(p['events']) or not hmac.compare_digest(mac,_mac(self.source.key,'heavy-graph-batch.v1',p)):raise QueueUnavailable('source batch integrity')
                for event in p['events']:ExecutionProjectionInbox._event(event)
                batches.append({'payload':p,'mac':mac});cursor=p['through']
            if through is not None and cursor!=through or not rows and cp['cursor']!=after:raise QueueUnavailable('source batch gap')
            return batches
    def _payload(self,after,previous,batches):
        if not batches or len(batches)>MAX_BATCHES:raise QueueUnavailable('invalid segment size')
        return {'schema':'heavy-archive-segment.v1','binding':self.binding,'after':after,'through':batches[-1]['payload']['through'],'previous':previous,'batches':batches}
    def _seal(self,after,payload):
        envelope={'payload':payload,'mac':_mac(self.key,'heavy-archive-segment.v1',payload)};raw=_canonical(envelope).encode()
        if len(raw)>MAX_BYTES:raise QueueUnavailable('segment byte budget')
        fd,tmp=tempfile.mkstemp(prefix='.segment-',dir=self.root)
        try:
            with os.fdopen(fd,'wb') as f:f.write(raw);f.flush();os.fsync(f.fileno())
            self._check()
            # The catalog write lock serializes all archive writers. Atomic
            # rename avoids a crash window with two links to the same inode.
            # The private directory is an installer-owned custody boundary.
            if os.path.lexists(self._file(after)):raise QueueUnavailable('segment already published')
            os.rename(tmp,self._file(after))
            directory=os.open(self.root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
            try:os.fsync(directory)
            finally:os.close(directory)
        finally:
            if os.path.exists(tmp):os.unlink(tmp)
        return envelope,hashlib.sha256(raw).hexdigest()
    def tick(self):
        with self._db() as c:
            cp=self._checkpoint(c);after=cp['cursor'];previous=cp['head']
            # O(1) catalog tail lookup plus at most one bounded segment read.
            # Historical corruption still requires the explicit streaming audit.
            tail=c.execute('SELECT * FROM archive_segment ORDER BY through DESC LIMIT 1').fetchone()
            if after:
                if tail is None or tail['through']!=after or tail['digest']!=previous:raise QueueUnavailable('archive tail mismatch')
                sealed=self._read(tail['start_after'])
                if sealed is None or sealed[1]!=previous or sealed[0]['payload'].get('through')!=after:raise QueueUnavailable('archive tail missing or corrupt')
            elif tail is not None:raise QueueUnavailable('archive checkpoint behind catalog')
            orphan=self._read(after)
            if orphan is not None:
                e,digest=orphan;p=e['payload'];through=p.get('through')
                if type(through) is not int or not after<through<=after+MAX_BATCHES*100:raise QueueUnavailable('orphan segment range')
                batches=self._source_batches(after,through=through)
                if p!=self._payload(after,previous,batches):raise QueueUnavailable('orphan source mismatch')
            else:
                batches=self._source_batches(after)
                if not batches:return {'status':'idle','cursor':after,'segments':cp['segments']}
                p=self._payload(after,previous,batches);e,digest=self._seal(after,p);through=p['through']
            self._check()
            c.execute('INSERT INTO archive_segment VALUES(?,?,?,?)',(after,through,digest,previous))
            c.execute('UPDATE archive_checkpoint SET cursor=?,head=?,segments=segments+1 WHERE id=1',(through,digest))
            return {'status':'committed','cursor':through,'segments':cp['segments']+1,'recovered_orphan':orphan is not None,'digest':digest}
    def audit(self):
        """Streaming verification of sealed segments, independent of source rows."""
        with self._db() as c:
            cp=self._checkpoint(c);cursor=0;previous=ZERO;count=0
            for row in c.execute('SELECT * FROM archive_segment ORDER BY start_after'):
                self._check();sealed=self._read(cursor)
                if sealed is None:raise QueueUnavailable('archived segment missing')
                e,digest=sealed;p=e['payload'];batches=p.get('batches')
                if not isinstance(batches,list) or not 1<=len(batches)<=MAX_BATCHES:raise QueueUnavailable('invalid archived batches')
                start=cursor
                for b in batches:
                    q=b['payload']
                    if q['binding']!=self.source.binding or type(q['after']) is not int or q['after']!=cursor or type(q['through']) is not int or not isinstance(q['events'],list) or not 1<=len(q['events'])<=100 or q['through']!=cursor+len(q['events']) or not hmac.compare_digest(b['mac'],_mac(self.source.key,'heavy-graph-batch.v1',q)):raise QueueUnavailable('archived batch integrity')
                    for event in q['events']:ExecutionProjectionInbox._event(event)
                    cursor=q['through']
                if p!=self._payload(start,previous,batches) or row['start_after']!=start or row['through']!=cursor or row['previous']!=previous or row['digest']!=digest:raise QueueUnavailable('archive chain mismatch')
                previous=digest;count+=1
            if (cursor,previous,count)!=(cp['cursor'],cp['head'],cp['segments']):raise QueueUnavailable('archive checkpoint audit mismatch')
            return {'status':'verified','cursor':cursor,'segments':count,'head':previous,'production_graph':False,'source_pruned':False}
