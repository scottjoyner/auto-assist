"""Private, rebuildable task-history index over a pinned authenticated archive.

The index is a trusted local cache, not an independent authority or production
store. Each returned event is verified against its original sealed segment.
Completeness is relative to the indexed checkpoint and trusted index custody.
"""
import hashlib
import hmac
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
from contextlib import contextmanager
from .heavy_graph_restore import GraphArchiveReader
from .heavy_graph_archive import ZERO,MAX_BATCHES
from .heavy_graph_delivery import _canonical,_mac,_open
from .heavy_task_queue import QueueUnavailable

_HEX=re.compile(r'[0-9a-f]{64}\Z')

class GraphHistoryIndex:
    def __init__(self,path,*,reader,authorize):
        self.path=Path(path);self.reader=reader;self.authorize=authorize
        if not self.path.is_absolute() or not isinstance(reader,GraphArchiveReader) or self.path.parent.resolve()==reader.root.resolve():raise ValueError('invalid history index destination')
        self._check()
        try:fd=os.open(self.path,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o600);os.close(fd)
        except FileExistsError:pass
        with self._db() as c:
            existing={r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
            if existing and existing!={'history_checkpoint','history_event'}:raise QueueUnavailable('unrelated history index')
            c.execute('CREATE TABLE IF NOT EXISTS history_checkpoint(id INTEGER PRIMARY KEY CHECK(id=1),binding TEXT NOT NULL,target_cursor INTEGER NOT NULL,target_head TEXT NOT NULL,cursor INTEGER NOT NULL,head TEXT NOT NULL)')
            c.execute('CREATE TABLE IF NOT EXISTS history_event(seq INTEGER PRIMARY KEY,task_ref TEXT NOT NULL,event_id TEXT NOT NULL UNIQUE,segment_after INTEGER NOT NULL,segment_digest TEXT NOT NULL,observed_at REAL NOT NULL)')
            c.execute('CREATE INDEX IF NOT EXISTS history_task_seq ON history_event(task_ref,seq)')
            c.execute('CREATE INDEX IF NOT EXISTS history_time_seq ON history_event(observed_at,seq)')
            c.execute('INSERT OR IGNORE INTO history_checkpoint VALUES(1,?,?,?,?,?)',(reader.binding,reader.cursor,reader.head,0,ZERO));self._checkpoint(c)
    def _check(self):
        self.reader._check();p=self.path.parent.lstat()
        if not stat.S_ISDIR(p.st_mode) or p.st_uid!=os.geteuid() or p.st_mode&0o077 or self.authorize(self.reader.source_binding,str(self.path)) is not True:raise QueueUnavailable('history index custody or authority')
    @contextmanager
    def _db(self,*,read=False):
        self._check();p=self.path.lstat()
        if not stat.S_ISREG(p.st_mode) or p.st_uid!=os.geteuid() or p.st_mode&0o077 or p.st_nlink!=1:raise QueueUnavailable('history index file custody')
        c=sqlite3.connect(self.path.as_uri()+('?mode=ro' if read else '?mode=rw'),uri=True,timeout=3,isolation_level=None);c.row_factory=sqlite3.Row
        try:
            if read:c.execute('PRAGMA query_only=ON')
            else:c.execute('PRAGMA synchronous=FULL')
            c.execute('BEGIN' if read else 'BEGIN IMMEDIATE');yield c;self._check();c.commit()
        except BaseException:c.rollback();raise
        finally:c.close()
    def _checkpoint(self,c):
        r=c.execute('SELECT * FROM history_checkpoint WHERE id=1').fetchone()
        if r is None or (r['binding'],r['target_cursor'],r['target_head'])!=(self.reader.binding,self.reader.cursor,self.reader.head) or type(r['cursor']) is not int or not 0<=r['cursor']<=self.reader.cursor or not isinstance(r['head'],str) or not _HEX.fullmatch(r['head']) or (r['cursor']==0)!=(r['head']==ZERO) or (r['cursor']==self.reader.cursor and r['head']!=self.reader.head):raise QueueUnavailable('history index checkpoint mismatch')
        return r
    def extend(self,new_reader):
        """Advance a trusted complete index to a newer independently pinned anchor.

        Authenticate the suffix before changing the target. Each segment then
        commits separately, and a crash can resume from its durable boundary.
        Existing rows are trusted cache state; build() is the explicit full audit.
        """
        old=self.reader
        if not isinstance(new_reader,GraphArchiveReader) or new_reader.binding!=old.binding or new_reader.source_binding!=old.source_binding or not hmac.compare_digest(new_reader.source_key,old.source_key) or new_reader.root.resolve()!=old.root.resolve() or new_reader.cursor<=old.cursor:raise ValueError('invalid newer history anchor')
        with self._db(read=True) as c:
            cp=self._checkpoint(c)
            if cp['cursor']!=old.cursor:raise QueueUnavailable('old history index incomplete')
        for _ in new_reader.segments(after=old.cursor,previous=old.head):pass
        new_reader._check()
        with self._db() as c:
            cp=self._checkpoint(c)
            if cp['cursor']!=old.cursor:raise QueueUnavailable('old history index changed')
            c.execute('UPDATE history_checkpoint SET target_cursor=?,target_head=? WHERE id=1',(new_reader.cursor,new_reader.head))
        self.reader=new_reader
        return self.catch_up()
    def catch_up(self):
        """Resume authenticated suffix indexing, with no full-prefix row scan."""
        with self._db(read=True) as c:
            cp=self._checkpoint(c);cursor=cp['cursor'];previous=cp['head']
        start_cursor=cursor
        for _ in self.reader.segments(after=cursor,previous=previous):pass
        for batches in self.reader.segments(after=cursor,previous=previous):
            start=cursor;p=self.reader._payload(start,previous,batches);digest=hashlib.sha256(_canonical({'payload':p,'mac':_mac(self.reader.key,'heavy-archive-segment.v1',p)}).encode()).hexdigest()
            rows=[]
            for batch in batches:
                for e in batch['payload']['events']:
                    cursor+=1;rows.append((cursor,e['task_ref'],e['event_id'],start,digest,e['observed_at']))
            with self._db() as c:
                cp=self._checkpoint(c)
                if (cp['cursor'],cp['head'])!=(start,previous):raise QueueUnavailable('history index concurrent advance')
                c.executemany('INSERT INTO history_event VALUES(?,?,?,?,?,?)',rows)
                c.execute('UPDATE history_checkpoint SET cursor=?,head=? WHERE id=1',(cursor,digest))
            previous=digest
        with self._db(read=True) as c:
            cp=self._checkpoint(c)
            if cp['cursor']!=self.reader.cursor:raise QueueUnavailable('history index incomplete')
        return {'status':'verified_suffix','cursor':cursor,'head':previous,'indexed_new_events':cursor-start_cursor,'production_graph':False}
    def build(self):
        """Validate full prefix, then commit one segment at a time; resume safely."""
        self.reader.audit();cursor=0;previous=ZERO
        for batches in self.reader.segments():
            start=cursor;p=self.reader._payload(start,previous,batches);digest=hashlib.sha256(_canonical({'payload':p,'mac':_mac(self.reader.key,'heavy-archive-segment.v1',p)}).encode()).hexdigest()
            rows=[]
            for batch in batches:
                for e in batch['payload']['events']:
                    cursor+=1;rows.append((cursor,e['task_ref'],e['event_id'],start,digest,e['observed_at']))
            with self._db() as c:
                cp=self._checkpoint(c)
                if cp['cursor']>=cursor:
                    actual=[tuple(r) for r in c.execute('SELECT seq,task_ref,event_id,segment_after,segment_digest,observed_at FROM history_event WHERE seq>? AND seq<=? ORDER BY seq',(start,cursor))]
                    if actual!=rows or (cp['cursor']==cursor and cp['head']!=digest):raise QueueUnavailable('history index replay mismatch')
                else:
                    if (cp['cursor'],cp['head'])!=(start,previous):raise QueueUnavailable('history index segment gap')
                    c.executemany('INSERT INTO history_event VALUES(?,?,?,?,?,?)',rows)
                    c.execute('UPDATE history_checkpoint SET cursor=?,head=? WHERE id=1',(cursor,digest))
            previous=digest
        with self._db(read=True) as c:
            cp=self._checkpoint(c)
            if cp['cursor']!=self.reader.cursor or c.execute('SELECT count(*) FROM history_event').fetchone()[0]!=self.reader.cursor:raise QueueUnavailable('history index incomplete')
        return {'status':'verified','cursor':self.reader.cursor,'head':self.reader.head,'production_graph':False}
    def task_page(self,task_ref,*,after=0,limit=50):
        if not isinstance(task_ref,str) or not _HEX.fullmatch(task_ref) or type(after) is not int or not 0<=after<=self.reader.cursor or type(limit) is not int or not 1<=limit<=100:raise ValueError('invalid history query')
        with self._db(read=True) as c:
            cp=self._checkpoint(c)
            if cp['cursor']!=self.reader.cursor:raise QueueUnavailable('history index incomplete')
            rows=c.execute('SELECT * FROM history_event WHERE task_ref=? AND seq>? ORDER BY seq LIMIT ?',(task_ref,after,limit+1)).fetchall()
            events=self._read_rows(rows[:limit])
            self._check()
            return {'events':events,'next_after':events[-1]['seq'] if events else after,'has_more':len(rows)>limit,'indexed_cursor':self.reader.cursor,'archive_head':self.reader.head,'scope':'pinned_authenticated_archive_prefix','production_graph':False}

    def _read_rows(self,rows):
        events=[];current=None;lookup={}
        for row in rows:
            self._check()
            if row['segment_after']!=current:
                current=row['segment_after'];sealed=self.reader._read(current)
                if sealed is None or sealed[1]!=row['segment_digest']:raise QueueUnavailable('history segment integrity')
                p=sealed[0]['payload'];lookup={};n=current
                if p.get('binding')!=self.reader.binding or type(p.get('after')) is not int or p['after']!=current or not isinstance(p.get('batches'),list) or not 1<=len(p['batches'])<=MAX_BATCHES:raise QueueUnavailable('history segment binding')
                for b in p['batches']:
                    q=_open(self.reader.source_key,'heavy-graph-batch.v1',b)
                    if q.get('binding')!=self.reader.source_binding or type(q.get('after')) is not int or q['after']!=n or not isinstance(q.get('events'),list) or not 1<=len(q['events'])<=100 or type(q.get('through')) is not int or q['through']!=n+len(q['events']):raise QueueUnavailable('history batch binding')
                    for e in q['events']:n+=1;lookup[n]=e
                if n!=p.get('through') or n>self.reader.cursor:raise QueueUnavailable('history segment range')
            e=lookup.get(row['seq'])
            if e is None or (e['task_ref'],e['event_id'],e['observed_at'])!=(row['task_ref'],row['event_id'],row['observed_at']):raise QueueUnavailable('history index evidence mismatch')
            events.append({'seq':row['seq'],'event':e})
        return events

    def time_page(self,*,start,end,after=None,limit=50):
        """Recorded timestamp range [start,end), stable (timestamp,seq) cursor.

        Time is recorded evidence, not a trusted wall clock or freshness proof.
        """
        if any(type(v) not in (int,float) or not math.isfinite(v) for v in (start,end)) or not start<end or type(limit) is not int or not 1<=limit<=100:raise ValueError('invalid history time range')
        if after is None:after=(start,0)
        if not isinstance(after,(tuple,list)) or len(after)!=2 or type(after[0]) not in (int,float) or not math.isfinite(after[0]) or not start<=after[0]<end or type(after[1]) is not int or not 0<=after[1]<=self.reader.cursor:raise ValueError('invalid history time cursor')
        with self._db(read=True) as c:
            cp=self._checkpoint(c)
            if cp['cursor']!=self.reader.cursor:raise QueueUnavailable('history index incomplete')
            rows=c.execute('SELECT * FROM history_event WHERE observed_at>=? AND observed_at<? AND (observed_at,seq)>(?,?) ORDER BY observed_at,seq LIMIT ?',(start,end,*after,limit+1)).fetchall()
            events=self._read_rows(rows[:limit]);self._check()
            return {'events':events,'next_after':[events[-1]['event']['observed_at'],events[-1]['seq']] if events else list(after),'has_more':len(rows)>limit,'indexed_cursor':self.reader.cursor,'archive_head':self.reader.head,'scope':'pinned_authenticated_archive_prefix','recorded_time_unverified':True,'production_graph':False}
