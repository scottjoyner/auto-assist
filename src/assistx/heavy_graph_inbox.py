"""Private destination staging inbox for heavy execution metadata.

No graph mutation, MCP write tool, or inference authority. A bounded source
page is committed atomically with its destination checkpoint. Only a trusted
owner-bound caller may fetch pages; the staging file is not the live graph.
"""
import hashlib
import hmac
import json
import math
import os
import re
import sqlite3
import stat
from contextlib import contextmanager
from pathlib import Path

from .heavy_graph_projection import export_transition_page
from .heavy_task_queue import QueueUnavailable

_HEX=re.compile(r'[0-9a-f]{64}\Z')
_EDGES={None:{'queued'},'queued':{'running','cancelled','expired'},'running':{'completed','partial','blocked','hold'},'hold':{'cancelled'}}
_TERMINAL={'completed','partial','blocked'}
_TASK_STATUSES={'queued','running','cancelled','expired','completed','partial','blocked','hold'}
_FINAL_STATUSES={'completed','partial','blocked','cancelled','expired'}

class ExecutionProjectionInbox:
    @classmethod
    def open_readonly(cls,path,*,source_id,owner,key,authorize,max_events=32768):
        """Open an existing inbox without creating tables, migrating, or writing."""
        self=cls.__new__(cls);self.path=Path(path)
        if not self.path.is_absolute() or not isinstance(source_id,str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}',source_id) or not isinstance(owner,str) or not owner.strip() or len(owner)>256 or not isinstance(key,bytes) or len(key)<32 or not callable(authorize) or type(max_events) is not int or not 100<=max_events<=131072:raise ValueError('invalid read-only inbox source configuration')
        self.owner=owner.strip().lower();self.key=key;self.authorize=authorize;self.max_events=max_events
        self.binding=hmac.new(key,('heavy-inbox.v1\n'+source_id+'\n'+self.owner).encode(),hashlib.sha256).hexdigest()
        self.retired_key=hmac.new(key,b'heavy-inbox-retired-event-index.v1\0'+bytes.fromhex(self.binding),hashlib.sha256).digest()
        self.task_key=hmac.new(key,b'heavy-inbox-task-index.v1\0'+bytes.fromhex(self.binding),hashlib.sha256).digest()
        self._check();self._parent()
        p=self.path.lstat()
        if not stat.S_ISREG(p.st_mode) or p.st_uid!=os.geteuid() or p.st_mode&0o077 or p.st_nlink!=1:raise QueueUnavailable('invalid read-only inbox database custody')
        c=sqlite3.connect(self.path.as_uri()+'?mode=ro',uri=True,timeout=3,isolation_level=None);c.row_factory=sqlite3.Row
        try:
            c.execute('PRAGMA query_only=ON');c.execute('BEGIN')
            self._checkpoint(c);self._retention(c)
            self._check()
            c.commit()
        except BaseException:
            c.rollback();raise
        finally:c.close()
        return self

    def __init__(self,path,*,source_id,owner,key,authorize,max_events=32768):
        self.path=Path(path)
        if not self.path.is_absolute() or not isinstance(source_id,str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}',source_id) or not isinstance(owner,str) or not owner.strip() or len(owner)>256 or not isinstance(key,bytes) or len(key)<32 or type(max_events) is not int or not 100<=max_events<=131072:raise ValueError('invalid inbox policy')
        self.owner=owner.strip().lower();self.key=key;self.authorize=authorize;self.max_events=max_events
        self.binding=hmac.new(key,('heavy-inbox.v1\n'+source_id+'\n'+self.owner).encode(),hashlib.sha256).hexdigest()
        self.retired_key=hmac.new(key,b'heavy-inbox-retired-event-index.v1\0'+bytes.fromhex(self.binding),hashlib.sha256).digest()
        self.task_key=hmac.new(key,b'heavy-inbox-task-index.v1\0'+bytes.fromhex(self.binding),hashlib.sha256).digest()
        self._check();self._parent()
        try:
            fd=os.open(self.path,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o600);os.close(fd)
        except FileExistsError:pass
        with self._db() as c:
            c.execute('CREATE TABLE IF NOT EXISTS inbox_checkpoint (singleton INTEGER PRIMARY KEY CHECK(singleton=1),binding TEXT NOT NULL,cursor INTEGER NOT NULL,event_count INTEGER NOT NULL,last_after INTEGER,last_digest TEXT)')
            c.execute('CREATE TABLE IF NOT EXISTS inbox_event (seq INTEGER PRIMARY KEY,event_id TEXT NOT NULL UNIQUE,task_ref TEXT NOT NULL,payload TEXT NOT NULL)')
            # Preserve old rowid cursors and pending batch identities exactly.
            if 'seq' not in {r['name'] for r in c.execute('PRAGMA table_info(inbox_event)')}:
                self._migration_headroom()
                cp=c.execute('SELECT event_count FROM inbox_checkpoint WHERE singleton=1').fetchone()
                count,low,high=c.execute('SELECT count(*),min(rowid),max(rowid) FROM inbox_event').fetchone()
                if cp is None or count!=cp['event_count'] or (count and (low!=1 or high!=count)):raise QueueUnavailable('legacy inbox sequence invalid')
                c.execute('CREATE TABLE inbox_event_v2 (seq INTEGER PRIMARY KEY,event_id TEXT NOT NULL UNIQUE,task_ref TEXT NOT NULL,payload TEXT NOT NULL)')
                c.execute('INSERT INTO inbox_event_v2 SELECT rowid,event_id,task_ref,payload FROM inbox_event ORDER BY rowid')
                c.execute('DROP TABLE inbox_event');c.execute('ALTER TABLE inbox_event_v2 RENAME TO inbox_event')
            c.execute('CREATE TABLE IF NOT EXISTS inbox_task (task_key BLOB PRIMARY KEY CHECK(length(task_key)=32),status TEXT NOT NULL) WITHOUT ROWID')
            task_columns={r['name'] for r in c.execute('PRAGMA table_info(inbox_task)')}
            if task_columns=={'task_ref','status'}:
                self._migration_headroom()
                c.execute('CREATE TABLE inbox_task_v2 (task_key BLOB PRIMARY KEY CHECK(length(task_key)=32),status TEXT NOT NULL) WITHOUT ROWID')
                count=0
                for row in c.execute('SELECT task_ref,status FROM inbox_task'):
                    if not isinstance(row['task_ref'],str) or not _HEX.fullmatch(row['task_ref']) or row['status'] not in _TASK_STATUSES:raise QueueUnavailable('legacy inbox task index invalid')
                    c.execute('INSERT INTO inbox_task_v2 VALUES(?,?)',(self._task_key(row['task_ref']),row['status']));count+=1
                if c.execute('SELECT count(*) FROM inbox_task_v2').fetchone()[0]!=count:raise QueueUnavailable('legacy inbox task index migration mismatch')
                c.execute('DROP TABLE inbox_task');c.execute('ALTER TABLE inbox_task_v2 RENAME TO inbox_task')
            elif task_columns!={'task_key','status'}:raise QueueUnavailable('unknown inbox task index schema')
            c.execute('CREATE TABLE IF NOT EXISTS inbox_retired_task (task_key BLOB PRIMARY KEY CHECK(length(task_key)=32)) WITHOUT ROWID')
            if {r['name']:r['type'].upper() for r in c.execute('PRAGMA table_info(inbox_retired_task)')}!={'task_key':'BLOB'}:raise QueueUnavailable('unknown inbox retired-task index schema')
            c.execute('INSERT OR IGNORE INTO inbox_checkpoint(singleton,binding,cursor,event_count) VALUES(1,?,0,0)',(self.binding,))
            c.execute('CREATE TABLE IF NOT EXISTS inbox_retention (id INTEGER PRIMARY KEY CHECK(id=1),through INTEGER NOT NULL,archive_binding TEXT,archive_head TEXT)')
            c.execute('INSERT OR IGNORE INTO inbox_retention VALUES(1,0,NULL,NULL)')
            c.execute('CREATE TABLE IF NOT EXISTS inbox_retired_event (event_key BLOB PRIMARY KEY CHECK(length(event_key)=32)) WITHOUT ROWID')
            columns={r['name'] for r in c.execute('PRAGMA table_info(inbox_retired_event)')}
            if columns=={'event_id'}:
                self._migration_headroom()
                c.execute('CREATE TABLE inbox_retired_event_v2 (event_key BLOB PRIMARY KEY CHECK(length(event_key)=32)) WITHOUT ROWID')
                count=0
                for row in c.execute('SELECT event_id FROM inbox_retired_event'):
                    event_id=row['event_id']
                    if not isinstance(event_id,str) or not _HEX.fullmatch(event_id):raise QueueUnavailable('legacy inbox replay index invalid')
                    c.execute('INSERT INTO inbox_retired_event_v2 VALUES(?)',(self._retired_event_key(event_id),));count+=1
                if c.execute('SELECT count(*) FROM inbox_retired_event_v2').fetchone()[0]!=count:raise QueueUnavailable('legacy inbox replay index migration mismatch')
                c.execute('DROP TABLE inbox_retired_event');c.execute('ALTER TABLE inbox_retired_event_v2 RENAME TO inbox_retired_event')
            elif columns!={'event_key'}:raise QueueUnavailable('unknown inbox replay index schema')
            self._checkpoint(c);self._retention(c)

    def _migration_headroom(self):
        try:
            database_bytes=self.path.stat().st_size;space=os.statvfs(self.path.parent);available=space.f_bavail*space.f_frsize
        except OSError as exc:raise QueueUnavailable('inbox migration headroom unavailable') from exc
        required=max(16*1024*1024,database_bytes*2)
        if available<required:raise QueueUnavailable('inbox migration disk headroom')
    def _retention(self,c):
        r=c.execute('SELECT * FROM inbox_retention WHERE id=1').fetchone();cp=self._checkpoint(c)
        if r is None or type(r['through']) is not int or not 0<=r['through']<=cp['event_count'] or (r['through']==0 and (r['archive_binding'] is not None or r['archive_head'] is not None)) or (r['through']>0 and any(not isinstance(r[k],str) or not _HEX.fullmatch(r[k]) for k in ('archive_binding','archive_head'))):raise QueueUnavailable('inbox retention checkpoint invalid')
        return r

    def _task_key(self,task_ref):
        if not isinstance(task_ref,str) or not _HEX.fullmatch(task_ref):raise QueueUnavailable('invalid inbox task identity')
        return hmac.new(self.task_key,b'heavy-inbox-task.v1\0'+bytes.fromhex(task_ref),hashlib.sha256).digest()
    def _retired_event_key(self,event_id):
        if not isinstance(event_id,str) or not _HEX.fullmatch(event_id):raise QueueUnavailable('invalid retired event identity')
        return hmac.new(self.retired_key,b'heavy-inbox-retired-event.v1\0'+bytes.fromhex(event_id),hashlib.sha256).digest()
    def _check(self):
        if self.authorize(self.owner) is not True:raise QueueUnavailable('inbox not authorized')
    def _parent(self):
        p=self.path.parent.lstat()
        if not stat.S_ISDIR(p.st_mode) or p.st_uid!=os.geteuid() or p.st_mode&0o077:raise QueueUnavailable('invalid inbox custody')
    @contextmanager
    def _db(self):
        self._check();self._parent();p=self.path.lstat()
        if not stat.S_ISREG(p.st_mode) or p.st_uid!=os.geteuid() or p.st_mode&0o077 or p.st_nlink!=1:raise QueueUnavailable('invalid inbox custody')
        c=sqlite3.connect(self.path,timeout=3,isolation_level=None);c.row_factory=sqlite3.Row
        try:
            c.execute('PRAGMA synchronous=FULL');c.execute('BEGIN IMMEDIATE');yield c;self._check();c.commit()
        except BaseException:c.rollback();raise
        finally:c.close()
    def _checkpoint(self,c):
        r=c.execute('SELECT * FROM inbox_checkpoint WHERE singleton=1').fetchone()
        if r is None or not hmac.compare_digest(r['binding'],self.binding):raise QueueUnavailable('inbox source or owner mismatch')
        return r
    def cursor(self):
        with self._db() as c:return self._checkpoint(c)['cursor']
    @staticmethod
    def _event(e):
        base={'schema','event_id','task_ref','previous','status','observed_at'}
        if not isinstance(e,dict) or not isinstance(e.get('status'),str) or (e.get('previous') is not None and not isinstance(e['previous'],str)) or e.get('status') not in _EDGES.get(e.get('previous'),set()):raise QueueUnavailable('invalid transition')
        retired=e.get('previous')=='hold' and e.get('status')=='cancelled'
        if retired and (not isinstance(e.get('retirement_ref'),str) or not _HEX.fullmatch(e['retirement_ref'])):raise QueueUnavailable('invalid retirement evidence')
        if set(e)!=base|({'artifact_ref','worker_receipt_count'} if e['status'] in _TERMINAL else {'retirement_ref'} if retired else set()) or e['schema']!='heavy-execution-transition.v1' or any(not isinstance(e[k],str) or not _HEX.fullmatch(e[k]) for k in ('event_id','task_ref')) or type(e['observed_at']) not in (int,float) or not math.isfinite(e['observed_at']):raise QueueUnavailable('invalid event envelope')
        if e['status'] in _TERMINAL and (not isinstance(e['artifact_ref'],str) or not _HEX.fullmatch(e['artifact_ref']) or type(e['worker_receipt_count']) is not int or not 0<=e['worker_receipt_count']<=128 or (e['status']=='completed' and e['worker_receipt_count']==0)):raise QueueUnavailable('invalid terminal evidence')
        return json.dumps(e,allow_nan=False,sort_keys=True,separators=(',',':'))
    def apply_page(self,after,page):
        """Trusted source adapter only; callers may not supply model-generated pages."""
        self._check()
        if type(after) is not int or after<0 or not isinstance(page,dict) or set(page)!={'events','next_after','has_more','delivery'} or page['delivery']!='requires_idempotent_destination_ack' or type(page['next_after']) is not int or type(page['has_more']) is not bool or not isinstance(page['events'],list) or len(page['events'])>100:raise QueueUnavailable('invalid page envelope')
        events=page['events'];end=page['next_after']
        if (events and end<after+len(events)) or (not events and (end!=after or page['has_more'])):raise QueueUnavailable('invalid page cursor')
        payloads=[self._event(e) for e in events]
        if len({e['event_id'] for e in events})!=len(events):raise QueueUnavailable('duplicate event in page')
        digest=hashlib.sha256(json.dumps(page,allow_nan=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()
        with self._db() as c:
            cp=self._checkpoint(c)
            if cp['cursor']!=after:
                if cp['cursor']==end and cp['last_after']==after and cp['last_digest']==digest:return {'status':'replayed','cursor':end,'inserted':0}
                raise QueueUnavailable('checkpoint conflict')
            if not events:return {'status':'idle','cursor':after,'inserted':0}
            if cp['event_count']-self._retention(c)['through']+len(events)>self.max_events:raise QueueUnavailable('inbox retention capacity')
            for sequence,(e,payload) in enumerate(zip(events,payloads),cp['event_count']+1):
                if c.execute('SELECT 1 FROM inbox_event WHERE event_id=? UNION ALL SELECT 1 FROM inbox_retired_event WHERE event_key=? LIMIT 1',(e['event_id'],self._retired_event_key(e['event_id']))).fetchone():raise QueueUnavailable('event replay outside checkpoint')
                task_key=self._task_key(e['task_ref'])
                if c.execute('SELECT 1 FROM inbox_retired_task WHERE task_key=?',(task_key,)).fetchone():raise QueueUnavailable('task replay outside checkpoint')
                old=c.execute('SELECT status FROM inbox_task WHERE task_key=?',(task_key,)).fetchone()
                if (old['status'] if old else None)!=e['previous']:raise QueueUnavailable('task transition conflict')
                c.execute('INSERT INTO inbox_event(seq,event_id,task_ref,payload) VALUES(?,?,?,?)',(sequence,e['event_id'],e['task_ref'],payload))
                c.execute('INSERT INTO inbox_task VALUES(?,?) ON CONFLICT(task_key) DO UPDATE SET status=excluded.status',(task_key,e['status']))
            c.execute('UPDATE inbox_checkpoint SET cursor=?,event_count=?,last_after=?,last_digest=? WHERE singleton=1',(end,cp['event_count']+len(events),after,digest))
            return {'status':'committed','cursor':end,'inserted':len(events)}
    def tick(self,queue,*,limit=50):
        after=self.cursor()
        page=export_transition_page(queue,self.owner,after=after,limit=limit,authorize=self.authorize,key=self.key)
        return self.apply_page(after,page)