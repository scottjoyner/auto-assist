"""Transactional graph-shaped staging destination, NOT the live SensorGraph DB.

Each accepted batch materializes pseudonymous task, transition and artifact
nodes with explicit relationship edges. Graph effects and batch receipt share
one SQLite transaction. The owner must separately qualify the production graph
writer and migration; this class is only for an isolated destination file.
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

from .heavy_graph_delivery import _canonical, accept_graph_batch
from .heavy_task_queue import QueueUnavailable


class ExecutionGraphStagingSink:
    @classmethod
    def open_readonly(cls,path,*,binding,key,authorize,max_events=32768):
        """Open an existing isolated staging database without schema writes or migration."""
        self=cls.__new__(cls);self.path=Path(path);self.binding=binding;self.key=key;self.authorize=authorize;self.max_events=max_events
        if not self.path.is_absolute() or not isinstance(binding,str) or not re.fullmatch(r'[0-9a-f]{64}',binding) or not isinstance(key,bytes) or len(key)<32 or not callable(authorize) or type(max_events) is not int or not 100<=max_events<=1_080_000:raise ValueError('invalid read-only staging source configuration')
        self.retired_key=hmac.new(key,b'heavy-staging-retired-node-index.v1\0'+bytes.fromhex(binding),hashlib.sha256).digest()
        self._check();self._parent()
        p=self.path.lstat()
        if not stat.S_ISREG(p.st_mode) or p.st_uid!=os.geteuid() or p.st_mode&0o077 or p.st_nlink!=1:raise QueueUnavailable('invalid read-only staging database custody')
        c=sqlite3.connect(self.path.as_uri()+'?mode=ro',uri=True,timeout=3,isolation_level=None);c.row_factory=sqlite3.Row
        try:
            c.execute('PRAGMA query_only=ON');c.execute('BEGIN')
            self._checkpoint(c);self._retention(c);self._counts(c)
            if c.execute('PRAGMA foreign_key_check').fetchone() is not None:raise QueueUnavailable('staging foreign key integrity')
            self._check()
            c.commit()
        except BaseException:
            c.rollback();raise
        finally:c.close()
        return self

    def __init__(self,path,*,binding,key,authorize,max_events=32768):
        self.path=Path(path);self.binding=binding;self.key=key;self.authorize=authorize;self.max_events=max_events
        if not self.path.is_absolute() or not isinstance(binding,str) or not re.fullmatch(r'[0-9a-f]{64}',binding) or not isinstance(key,bytes) or len(key)<32 or type(max_events) is not int or not 100<=max_events<=1_080_000:raise ValueError('invalid staging sink configuration')
        self.retired_key=hmac.new(key,b'heavy-staging-retired-node-index.v1\0'+bytes.fromhex(binding),hashlib.sha256).digest()
        self._check();self._parent()
        try:
            fd=os.open(self.path,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o600);os.close(fd)
        except FileExistsError:pass
        with self._db() as c:
            # Never attach this schema to an existing unrelated database.
            existing={r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
            allowed={'staging_checkpoint','staging_node','staging_edge','staging_batch'}
            retention_legacy={'staging_retention','staging_retired_batch','staging_retired_node'}
            retention=retention_legacy|{'staging_retired_task'}
            valid_existing=(allowed,allowed|{'staging_counts'},allowed|{'staging_counts'}|retention_legacy,allowed|retention_legacy,allowed|{'staging_counts'}|retention,allowed|retention)
            if existing and existing not in valid_existing:raise QueueUnavailable('not an isolated graph staging database')
            c.execute('CREATE TABLE IF NOT EXISTS staging_checkpoint (singleton INTEGER PRIMARY KEY CHECK(singleton=1),binding TEXT NOT NULL,cursor INTEGER NOT NULL,event_count INTEGER NOT NULL)')
            c.execute('CREATE TABLE IF NOT EXISTS staging_node (id BLOB PRIMARY KEY CHECK(length(id)=32),kind TEXT NOT NULL,payload TEXT NOT NULL) WITHOUT ROWID')
            c.execute('CREATE TABLE IF NOT EXISTS staging_edge (src BLOB NOT NULL CHECK(length(src)=32),dst BLOB NOT NULL CHECK(length(dst)=32),relation TEXT NOT NULL,PRIMARY KEY(src,dst,relation),FOREIGN KEY(src) REFERENCES staging_node(id),FOREIGN KEY(dst) REFERENCES staging_node(id)) WITHOUT ROWID')
            c.execute('CREATE TABLE IF NOT EXISTS staging_batch (mac TEXT PRIMARY KEY,payload TEXT NOT NULL,through INTEGER NOT NULL UNIQUE)')
            node_columns={r['name']:r['type'].upper() for r in c.execute('PRAGMA table_info(staging_node)')}
            edge_columns={r['name']:r['type'].upper() for r in c.execute('PRAGMA table_info(staging_edge)')}
            if node_columns=={'id':'TEXT','kind':'TEXT','payload':'TEXT'} and edge_columns=={'src':'TEXT','dst':'TEXT','relation':'TEXT'}:
                self._migration_headroom()
                c.execute('CREATE TABLE staging_node_v2 (id BLOB PRIMARY KEY CHECK(length(id)=32),kind TEXT NOT NULL,payload TEXT NOT NULL) WITHOUT ROWID')
                node_count=0
                for row in c.execute('SELECT id,kind,payload FROM staging_node'):
                    node_id=row['id']
                    if not isinstance(node_id,str) or not isinstance(row['payload'],str) or row['kind'] not in ('task','transition','artifact') or not node_id.startswith(row['kind']+':'):raise QueueUnavailable('legacy staging node identity invalid')
                    c.execute('INSERT INTO staging_node_v2 VALUES(?,?,?)',(self._node_key(node_id),row['kind'],row['payload']));node_count+=1
                if c.execute('SELECT count(*) FROM staging_node_v2').fetchone()[0]!=node_count:raise QueueUnavailable('legacy staging node migration mismatch')
                c.execute('CREATE TABLE staging_edge_v2 (src BLOB NOT NULL CHECK(length(src)=32),dst BLOB NOT NULL CHECK(length(dst)=32),relation TEXT NOT NULL,PRIMARY KEY(src,dst,relation),FOREIGN KEY(src) REFERENCES staging_node_v2(id),FOREIGN KEY(dst) REFERENCES staging_node_v2(id)) WITHOUT ROWID')
                edge_count=0
                for row in c.execute('SELECT src,dst,relation FROM staging_edge'):
                    if not isinstance(row['src'],str) or not isinstance(row['dst'],str) or row['relation'] not in ('HAS_TRANSITION','HAS_ARTIFACT'):raise QueueUnavailable('legacy staging edge identity invalid')
                    source_kind=row['src'].split(':',1)[0];destination_kind=row['dst'].split(':',1)[0]
                    expected_kinds=('task','transition') if row['relation']=='HAS_TRANSITION' else ('transition','artifact')
                    if (source_kind,destination_kind)!=expected_kinds:raise QueueUnavailable('legacy staging edge kind mismatch')
                    c.execute('INSERT INTO staging_edge_v2 VALUES(?,?,?)',(self._node_key(row['src']),self._node_key(row['dst']),row['relation']));edge_count+=1
                if c.execute('SELECT count(*) FROM staging_edge_v2').fetchone()[0]!=edge_count or c.execute('PRAGMA foreign_key_check(staging_edge_v2)').fetchone() is not None:raise QueueUnavailable('legacy staging edge migration mismatch')
                c.execute('DROP TABLE staging_edge');c.execute('DROP TABLE staging_node');c.execute('ALTER TABLE staging_node_v2 RENAME TO staging_node');c.execute('ALTER TABLE staging_edge_v2 RENAME TO staging_edge')
            elif node_columns!={'id':'BLOB','kind':'TEXT','payload':'TEXT'} or edge_columns!={'src':'BLOB','dst':'BLOB','relation':'TEXT'}:raise QueueUnavailable('unknown staging graph identifier schema')
            c.execute('INSERT OR IGNORE INTO staging_checkpoint VALUES(1,?,0,0)',(binding,));self._checkpoint(c)
            if 'staging_counts' not in existing:
                if retention_legacy<=existing and (c.execute('SELECT through FROM staging_retention WHERE id=1').fetchone()[0]!=0 or c.execute('SELECT 1 FROM staging_retired_batch LIMIT 1').fetchone() or c.execute('SELECT 1 FROM staging_retired_node LIMIT 1').fetchone() or ('staging_retired_task' in existing and c.execute('SELECT 1 FROM staging_retired_task LIMIT 1').fetchone())):raise QueueUnavailable('retired staging counter reconstruction requires audit')
                c.execute('CREATE TABLE staging_counts (kind TEXT PRIMARY KEY,n INTEGER NOT NULL CHECK(n>=0))')
                c.execute('INSERT INTO staging_counts VALUES(?,?)',('edges',c.execute('SELECT count(*) FROM staging_edge').fetchone()[0]))
                c.execute('INSERT INTO staging_counts VALUES(?,?)',('batches',c.execute('SELECT count(*) FROM staging_batch').fetchone()[0]))
                for kind,n in c.execute('SELECT kind,count(*) FROM staging_node GROUP BY kind').fetchall():
                    if kind not in ('task','transition','artifact'):raise QueueUnavailable('unknown graph kind')
                    c.execute('INSERT INTO staging_counts VALUES(?,?)',(kind,n))
            c.execute('CREATE TABLE IF NOT EXISTS staging_retention (id INTEGER PRIMARY KEY CHECK(id=1),through INTEGER NOT NULL,archive_binding TEXT,archive_head TEXT)')
            c.execute('INSERT OR IGNORE INTO staging_retention VALUES(1,0,NULL,NULL)')
            c.execute('CREATE TABLE IF NOT EXISTS staging_retired_batch (mac BLOB PRIMARY KEY CHECK(length(mac)=32),through INTEGER NOT NULL UNIQUE,digest BLOB NOT NULL CHECK(length(digest)=32)) WITHOUT ROWID')
            batch_columns={r['name']:r['type'].upper() for r in c.execute('PRAGMA table_info(staging_retired_batch)')}
            if batch_columns=={'mac':'TEXT','through':'INTEGER','digest':'TEXT'}:
                self._migration_headroom()
                c.execute('CREATE TABLE staging_retired_batch_v2 (mac BLOB PRIMARY KEY CHECK(length(mac)=32),through INTEGER NOT NULL UNIQUE,digest BLOB NOT NULL CHECK(length(digest)=32)) WITHOUT ROWID')
                count=0
                for row in c.execute('SELECT mac,through,digest FROM staging_retired_batch'):
                    if not isinstance(row['mac'],str) or not re.fullmatch(r'[0-9a-f]{64}',row['mac']) or not isinstance(row['digest'],str) or not re.fullmatch(r'[0-9a-f]{64}',row['digest']) or type(row['through']) is not int:raise QueueUnavailable('legacy staging batch replay index invalid')
                    c.execute('INSERT INTO staging_retired_batch_v2 VALUES(?,?,?)',(bytes.fromhex(row['mac']),row['through'],bytes.fromhex(row['digest'])));count+=1
                if c.execute('SELECT count(*) FROM staging_retired_batch_v2').fetchone()[0]!=count:raise QueueUnavailable('legacy staging batch replay index migration mismatch')
                c.execute('DROP TABLE staging_retired_batch');c.execute('ALTER TABLE staging_retired_batch_v2 RENAME TO staging_retired_batch')
            elif batch_columns!={'mac':'BLOB','through':'INTEGER','digest':'BLOB'}:raise QueueUnavailable('unknown staging batch replay index schema')
            c.execute('CREATE TABLE IF NOT EXISTS staging_retired_node (node_key BLOB PRIMARY KEY CHECK(length(node_key)=32)) WITHOUT ROWID')
            c.execute('CREATE TABLE IF NOT EXISTS staging_retired_task (task_key BLOB PRIMARY KEY CHECK(length(task_key)=32)) WITHOUT ROWID')
            if {r['name']:r['type'].upper() for r in c.execute('PRAGMA table_info(staging_retired_task)')}!={'task_key':'BLOB'}:raise QueueUnavailable('unknown staging retired-task index schema')
            columns={r['name'] for r in c.execute('PRAGMA table_info(staging_retired_node)')}
            if columns=={'id'}:
                self._migration_headroom()
                c.execute('CREATE TABLE staging_retired_node_v2 (node_key BLOB PRIMARY KEY CHECK(length(node_key)=32)) WITHOUT ROWID')
                count=0
                for row in c.execute('SELECT id FROM staging_retired_node'):
                    node_id=row['id']
                    if not isinstance(node_id,str) or not re.fullmatch(r'(?:transition|artifact):[0-9a-f]{64}',node_id):raise QueueUnavailable('legacy staging replay index invalid')
                    c.execute('INSERT INTO staging_retired_node_v2 VALUES(?)',(self._retired_node_key(node_id),));count+=1
                if c.execute('SELECT count(*) FROM staging_retired_node_v2').fetchone()[0]!=count:raise QueueUnavailable('legacy staging replay index migration mismatch')
                c.execute('DROP TABLE staging_retired_node');c.execute('ALTER TABLE staging_retired_node_v2 RENAME TO staging_retired_node')
            elif columns!={'node_key'}:raise QueueUnavailable('unknown staging replay index schema')
            self._counts(c)
    def _migration_headroom(self):
        try:
            database_bytes=self.path.stat().st_size;space=os.statvfs(self.path.parent);available=space.f_bavail*space.f_frsize
        except OSError as exc:raise QueueUnavailable('staging migration headroom unavailable') from exc
        required=max(16*1024*1024,database_bytes*2)
        if available<required:raise QueueUnavailable('staging migration disk headroom')
    def _retention(self,c):
        r=c.execute('SELECT * FROM staging_retention WHERE id=1').fetchone();cp=self._checkpoint(c)
        if r is None or type(r['through']) is not int or not 0<=r['through']<=cp['event_count'] or (not r['through'] and (r['archive_binding'] is not None or r['archive_head'] is not None)) or (r['through'] and any(not isinstance(r[k],str) or not re.fullmatch(r'[0-9a-f]{64}',r[k]) for k in ('archive_binding','archive_head'))):raise QueueUnavailable('staging retention checkpoint invalid')
        return r
    def _counts(self,c):
        rows=dict(c.execute('SELECT kind,n FROM staging_counts').fetchall());cp=self._checkpoint(c);hot=cp['event_count']-self._retention(c)['through']
        if not {'edges','batches'}<=rows.keys() or not rows.keys()<={'edges','batches','task','transition','artifact'} or any(type(n) is not int or n<0 for n in rows.values()) or rows.get('transition',0)!=hot or rows['edges']!=hot+rows.get('artifact',0) or not 0<=rows['batches']<=cp['event_count'] or rows.get('task',0)>cp['event_count'] or rows.get('artifact',0)>rows.get('task',0):raise QueueUnavailable('staging count invariant')
        return rows

    def _node_key(self,node_id):
        if not isinstance(node_id,str) or not re.fullmatch(r'(?:task|transition|artifact):[0-9a-f]{64}',node_id):raise QueueUnavailable('invalid graph node identity')
        return hmac.new(self.retired_key,b'heavy-staging-retired-node.v1\0'+node_id.encode(),hashlib.sha256).digest()
    def _retired_node_key(self,node_id):
        if not isinstance(node_id,str) or not re.fullmatch(r'(?:transition|artifact):[0-9a-f]{64}',node_id):raise QueueUnavailable('invalid retired graph node identity')
        return self._node_key(node_id)
    def _check(self):
        if self.authorize(self.binding) is not True:raise QueueUnavailable('graph staging not authorized')
    def _parent(self):
        p=self.path.parent.lstat()
        if not stat.S_ISDIR(p.st_mode) or p.st_uid!=os.geteuid() or p.st_mode&0o077:raise QueueUnavailable('invalid staging custody')
    @contextmanager
    def _db(self):
        self._check();self._parent();p=self.path.lstat()
        if not stat.S_ISREG(p.st_mode) or p.st_uid!=os.geteuid() or p.st_mode&0o077 or p.st_nlink!=1:raise QueueUnavailable('invalid staging custody')
        c=sqlite3.connect(self.path,timeout=3,isolation_level=None);c.row_factory=sqlite3.Row
        try:
            c.execute('PRAGMA foreign_keys=ON');c.execute('PRAGMA synchronous=FULL');c.execute('BEGIN IMMEDIATE');yield c;self._check();c.commit()
        except BaseException:c.rollback();raise
        finally:c.close()
    def _checkpoint(self,c):
        r=c.execute('SELECT * FROM staging_checkpoint WHERE singleton=1').fetchone()
        if r is None or not hmac.compare_digest(r['binding'],self.binding):raise QueueUnavailable('staging binding mismatch')
        return r
    def _commit(self,mac,payload):
        raw=_canonical(payload)
        with self._db() as c:
            cp=self._checkpoint(c);self._counts(c)
            old=c.execute('SELECT payload FROM staging_batch WHERE mac=?',(mac,)).fetchone()
            if old is not None:
                if old['payload']!=raw:raise QueueUnavailable('batch replay mismatch')
                return True
            retired=c.execute('SELECT through,digest FROM staging_retired_batch WHERE mac=?',(bytes.fromhex(mac),)).fetchone()
            if retired is not None:
                if retired['through']!=payload['through'] or not hmac.compare_digest(retired['digest'],hashlib.sha256(raw.encode()).digest()):raise QueueUnavailable('retired batch replay mismatch')
                return True
            if cp['cursor']!=payload['after']:raise QueueUnavailable('destination cursor conflict')
            if cp['event_count']-self._retention(c)['through']+len(payload['events'])>self.max_events:raise QueueUnavailable('staging retention capacity')
            delta={'task':0,'transition':0,'artifact':0,'edges':0,'batches':1}
            for e in payload['events']:
                task='task:'+e['task_ref'];event='transition:'+e['event_id']
                task_key=self._node_key(task);event_key=self._node_key(event)
                if c.execute('SELECT 1 FROM staging_retired_task WHERE task_key=?',(task_key,)).fetchone():raise QueueUnavailable('retired task replay')
                prior=c.execute('SELECT payload FROM staging_node WHERE id=? AND kind=?',(task_key,'task')).fetchone()
                previous=json.loads(prior['payload'])['status'] if prior else None
                if previous!=e['previous']:raise QueueUnavailable('destination transition conflict')
                task_payload=_canonical({'status':e['status']})
                if prior:c.execute('UPDATE staging_node SET payload=? WHERE id=?',(task_payload,task_key))
                else:
                    c.execute('INSERT INTO staging_node VALUES(?,?,?)',(task_key,'task',task_payload));delta['task']+=1
                if c.execute('SELECT 1 FROM staging_retired_node WHERE node_key=?',(event_key,)).fetchone():raise QueueUnavailable('retired transition replay')
                c.execute('INSERT INTO staging_node VALUES(?,?,?)',(event_key,'transition',_canonical(e)))
                c.execute('INSERT INTO staging_edge VALUES(?,?,?)',(task_key,event_key,'HAS_TRANSITION'));delta['transition']+=1;delta['edges']+=1
                if 'artifact_ref' in e:
                    artifact='artifact:'+e['artifact_ref'];artifact_key=self._node_key(artifact)
                    if c.execute('SELECT 1 FROM staging_retired_node WHERE node_key=?',(artifact_key,)).fetchone():raise QueueUnavailable('retired artifact replay')
                    c.execute('INSERT INTO staging_node VALUES(?,?,?)',(artifact_key,'artifact',_canonical({'worker_receipt_count':e['worker_receipt_count']})))
                    c.execute('INSERT INTO staging_edge VALUES(?,?,?)',(event_key,artifact_key,'HAS_ARTIFACT'));delta['artifact']+=1;delta['edges']+=1
            c.execute('INSERT INTO staging_batch VALUES(?,?,?)',(mac,raw,payload['through']))
            c.execute('UPDATE staging_checkpoint SET cursor=?,event_count=? WHERE singleton=1',(payload['through'],cp['event_count']+len(payload['events'])))
            for kind,n in delta.items():
                if n:c.execute('INSERT INTO staging_counts VALUES(?,?) ON CONFLICT(kind) DO UPDATE SET n=n+excluded.n',(kind,n))
            self._counts(c)
            return True
    def accept(self,batch):
        return accept_graph_batch(batch,key=self.key,binding=self.binding,authorize=self.authorize,commit=self._commit)
    def health(self):
        with self._db() as c:
            cp=self._checkpoint(c);counts=self._counts(c)
            result={'cursor':cp['cursor'],'events':cp['event_count'],'nodes':{k:v for k,v in counts.items() if k in ('task','transition','artifact') and v},'edges':counts['edges'],'batches':counts['batches'],'production_graph':False}
            retired=self._retention(c)['through']
            if retired:result.update(retired_events=retired,hot_events=cp['event_count']-retired)
            return result
    def audit_counts(self):
        """Explicit bounded staging audit; unlike health, deliberately scans rows."""
        with self._db() as c:
            expected={k:v for k,v in self._counts(c).items() if v or k in ('edges','batches')}
            actual=dict(c.execute('SELECT kind,count(*) FROM staging_node GROUP BY kind').fetchall())
            actual.update(edges=c.execute('SELECT count(*) FROM staging_edge').fetchone()[0],batches=c.execute('SELECT count(*) FROM staging_batch').fetchone()[0]+c.execute('SELECT count(*) FROM staging_retired_batch').fetchone()[0])
            if expected!=actual or c.execute('PRAGMA foreign_key_check').fetchone() is not None:raise QueueUnavailable('staging audit mismatch')
            return {'status':'verified','counts':actual,'production_graph':False}