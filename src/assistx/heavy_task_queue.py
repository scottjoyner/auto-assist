"""Private durable read-only delegation queue; not AssistX execution authority.

No automatic retry after an ambiguous running claim. An independently approved
worker must mediate all inference through the fenced broker. HTTP submission
only creates a request, never a runtime grant or executor claim.
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import stat
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from .heavy_capability import WorkerCapabilities

class QueueError(RuntimeError): pass
class QueueConflict(QueueError): pass
class QueueUnavailable(QueueError): pass

class HeavyTaskQueue:
    def __init__(self,path,*,max_active_per_owner=8,ttl_seconds=900,max_active_total=32,max_retained=2048):
        self.path=Path(path)
        if not self.path.is_absolute() or type(max_active_per_owner) is not int or not 1<=max_active_per_owner<=32 or type(ttl_seconds) is not int or not 60<=ttl_seconds<=3600:
            raise ValueError('invalid queue configuration')
        if type(max_active_total) is not int or not max_active_per_owner<=max_active_total<=128 or type(max_retained) is not int or not max_active_total<=max_retained<=8192:raise ValueError('invalid global capacity')
        self.limit=max_active_per_owner;self.ttl=ttl_seconds;self.total=max_active_total;self.retained=max_retained
        parent=self.path.parent.lstat()
        if not stat.S_ISDIR(parent.st_mode) or parent.st_uid!=os.geteuid() or parent.st_mode&0o077:raise QueueUnavailable('invalid custody')
        try:
            fd=os.open(self.path,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o600);os.close(fd)
        except FileExistsError:pass
        with self._db() as c:
            c.execute('''CREATE TABLE IF NOT EXISTS heavy_request (
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, idem TEXT NOT NULL,
                digest TEXT NOT NULL, query TEXT NOT NULL, status TEXT NOT NULL,
                created REAL NOT NULL, deadline REAL NOT NULL, claim_hash TEXT,
                worker TEXT, result TEXT, UNIQUE(owner,idem))''')
            c.execute('CREATE INDEX IF NOT EXISTS heavy_request_ready ON heavy_request(status,created)')
            c.execute('''CREATE TABLE IF NOT EXISTS heavy_artifact (
                task_id TEXT PRIMARY KEY, ref TEXT NOT NULL UNIQUE, payload TEXT NOT NULL,
                FOREIGN KEY(task_id) REFERENCES heavy_request(id))''')
            c.execute('''CREATE TABLE IF NOT EXISTS heavy_transition (
                seq INTEGER PRIMARY KEY, task_id TEXT NOT NULL, previous TEXT,
                status TEXT NOT NULL, observed_at REAL NOT NULL,
                FOREIGN KEY(task_id) REFERENCES heavy_request(id))''')
            c.execute('CREATE INDEX IF NOT EXISTS heavy_transition_task ON heavy_transition(task_id,seq)')
            # One-time transactional backfill preserves existing global cursors.
            new_index=c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='heavy_transition_owner'").fetchone() is None
            c.execute('CREATE TABLE IF NOT EXISTS heavy_transition_owner (owner TEXT NOT NULL,seq INTEGER NOT NULL UNIQUE,PRIMARY KEY(owner,seq),FOREIGN KEY(seq) REFERENCES heavy_transition(seq)) WITHOUT ROWID')
            if new_index:
                c.execute('INSERT INTO heavy_transition_owner SELECT q.owner,t.seq FROM heavy_transition t JOIN heavy_request q ON q.id=t.task_id')
                if c.execute('SELECT count(*) FROM heavy_transition_owner').fetchone()[0]!=c.execute('SELECT count(*) FROM heavy_transition').fetchone()[0]:raise QueueUnavailable('transition owner index backfill mismatch')
            c.execute("""CREATE TRIGGER IF NOT EXISTS heavy_transition_owner_insert AFTER INSERT ON heavy_transition
                BEGIN INSERT INTO heavy_transition_owner(owner,seq) SELECT owner,NEW.seq FROM heavy_request WHERE id=NEW.task_id; END""")
            c.execute('CREATE TABLE IF NOT EXISTS heavy_plan (id TEXT PRIMARY KEY,owner TEXT NOT NULL,idem TEXT NOT NULL,digest TEXT NOT NULL,created REAL NOT NULL,deadline REAL NOT NULL,UNIQUE(owner,idem))')
            c.execute('CREATE TABLE IF NOT EXISTS heavy_task_policy (task_id TEXT PRIMARY KEY,required_context INTEGER NOT NULL,capabilities TEXT NOT NULL,FOREIGN KEY(task_id) REFERENCES heavy_request(id))')
            c.execute('CREATE TABLE IF NOT EXISTS heavy_plan_origin (plan_id TEXT PRIMARY KEY,original_digest TEXT NOT NULL,planner_receipt TEXT NOT NULL,FOREIGN KEY(plan_id) REFERENCES heavy_plan(id))')
            c.execute('CREATE TABLE IF NOT EXISTS heavy_plan_node (plan_id TEXT NOT NULL,name TEXT NOT NULL,task_id TEXT NOT NULL UNIQUE,PRIMARY KEY(plan_id,name),FOREIGN KEY(plan_id) REFERENCES heavy_plan(id),FOREIGN KEY(task_id) REFERENCES heavy_request(id))')
            c.execute('CREATE TABLE IF NOT EXISTS heavy_dependency (task_id TEXT NOT NULL,predecessor TEXT NOT NULL,PRIMARY KEY(task_id,predecessor),FOREIGN KEY(task_id) REFERENCES heavy_request(id),FOREIGN KEY(predecessor) REFERENCES heavy_request(id))')
            c.execute('CREATE INDEX IF NOT EXISTS heavy_dependency_predecessor ON heavy_dependency(predecessor,task_id)')
            c.execute('CREATE TABLE IF NOT EXISTS heavy_resource_group (name TEXT PRIMARY KEY,capacity INTEGER NOT NULL CHECK(capacity BETWEEN 1 AND 16))')
            c.execute('CREATE TABLE IF NOT EXISTS heavy_group_worker (worker TEXT PRIMARY KEY,group_name TEXT NOT NULL,FOREIGN KEY(group_name) REFERENCES heavy_resource_group(name))')
            c.execute('CREATE INDEX IF NOT EXISTS heavy_group_worker_group ON heavy_group_worker(group_name,worker)')
            c.execute('CREATE INDEX IF NOT EXISTS heavy_request_worker_state ON heavy_request(worker,status)')
            c.execute('CREATE TABLE IF NOT EXISTS heavy_worker_exploration (worker TEXT PRIMARY KEY,skipped INTEGER NOT NULL CHECK(skipped BETWEEN 0 AND 3),selected INTEGER NOT NULL DEFAULT 0,FOREIGN KEY(worker) REFERENCES heavy_group_worker(worker))')
            c.execute('CREATE TABLE IF NOT EXISTS heavy_retired_worker (worker TEXT PRIMARY KEY,retired_at REAL NOT NULL,task_id TEXT NOT NULL,FOREIGN KEY(task_id) REFERENCES heavy_request(id))')
            c.execute('CREATE TABLE IF NOT EXISTS heavy_hold_reconciliation (task_id TEXT PRIMARY KEY,digest TEXT NOT NULL,payload TEXT NOT NULL,FOREIGN KEY(task_id) REFERENCES heavy_request(id))')
            c.execute('''CREATE TRIGGER IF NOT EXISTS heavy_created AFTER INSERT ON heavy_request
                BEGIN INSERT INTO heavy_transition(task_id,previous,status,observed_at)
                VALUES(NEW.id,NULL,NEW.status,NEW.created); END''')
            c.execute('''CREATE TRIGGER IF NOT EXISTS heavy_changed AFTER UPDATE OF status ON heavy_request
                WHEN OLD.status<>NEW.status BEGIN
                INSERT INTO heavy_transition(task_id,previous,status,observed_at)
                VALUES(NEW.id,OLD.status,NEW.status,(julianday('now')-2440587.5)*86400.0); END''')


    def _check_custody(self):
        parent=self.path.parent.lstat();info=self.path.lstat()
        if not stat.S_ISDIR(parent.st_mode) or parent.st_uid!=os.geteuid() or parent.st_mode&0o077 or not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_mode&0o077 or info.st_nlink!=1:raise QueueUnavailable('invalid custody')
    @contextmanager
    def _read_snapshot(self):
        self._check_custody()
        c=sqlite3.connect(self.path.as_uri()+'?mode=ro',uri=True,timeout=3,isolation_level=None);c.row_factory=sqlite3.Row
        try:
            c.execute('PRAGMA query_only=ON');c.execute('BEGIN');yield c;c.commit()
        except BaseException:c.rollback();raise
        finally:c.close()
    @contextmanager
    def _db(self):
        self._check_custody()
        c=sqlite3.connect(self.path,timeout=3,isolation_level=None);c.row_factory=sqlite3.Row
        try:
            c.execute('PRAGMA foreign_keys=ON');c.execute('PRAGMA synchronous=FULL');c.execute('BEGIN IMMEDIATE');yield c;c.commit()
        except BaseException:c.rollback();raise
        finally:c.close()

    @staticmethod
    def _owner(owner):
        if not isinstance(owner,str) or not owner.strip() or len(owner)>256:raise ValueError('invalid owner')
        return owner.strip().lower()
    @staticmethod
    def _view(r):
        return {'task_id':r['id'],'status':r['status'],'created_at':r['created'],'deadline_at':r['deadline'],
                'result':json.loads(r['result']) if r['result'] else None}
    @staticmethod
    def _expire(c,now):
        c.execute("UPDATE heavy_request SET status='expired' WHERE status='queued' AND deadline<=?",(now,))
        c.execute("UPDATE heavy_request SET status='hold' WHERE status='running' AND deadline<=?",(now,))
        # A failed terminal predecessor cancels descendants, not ambiguous HOLD.
        # The plan is capped at eight nodes; propagation is bounded by that depth.
        for _ in range(8):
            n=c.execute("UPDATE heavy_request SET status='cancelled' WHERE status='queued' AND id IN (SELECT d.task_id FROM heavy_dependency d JOIN heavy_request p ON p.id=d.predecessor WHERE p.status IN ('partial','blocked','expired','cancelled'))").rowcount
            if not n:break

    def submit(self,owner,key,query,*,ready=None):
        owner=self._owner(owner)
        if not isinstance(key,str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}',key) or not isinstance(query,str) or not query.strip() or len(query)>12000:raise ValueError('invalid request')
        digest=hashlib.sha256(query.encode()).hexdigest();now=time.time()
        with self._db() as c:
            self._expire(c,now)
            old=c.execute('SELECT * FROM heavy_request WHERE owner=? AND idem=?',(owner,key)).fetchone()
            if old:
                if old['digest']!=digest:raise QueueConflict('idempotency conflict')
                return self._view(old)
            if ready is not None and ready() is not True:raise QueueUnavailable('worker unavailable')
            if c.execute("SELECT count(*) FROM heavy_request WHERE owner=? AND status IN ('queued','running','hold')",(owner,)).fetchone()[0]>=self.limit:raise QueueUnavailable('queue capacity')
            if c.execute("SELECT count(*) FROM heavy_request WHERE status IN ('queued','running','hold')").fetchone()[0]>=self.total:raise QueueUnavailable('global queue capacity')
            if c.execute("SELECT count(*) FROM heavy_request").fetchone()[0]>=self.retained:raise QueueUnavailable('retention capacity; operator reconciliation required')
            ident=uuid.uuid4().hex
            c.execute("INSERT INTO heavy_request(id,owner,idem,digest,query,status,created,deadline) VALUES(?,?,?,?,?,'queued',?,?)",(ident,owner,key,digest,query,now,now+self.ttl))
            return self._view(c.execute('SELECT * FROM heavy_request WHERE id=?',(ident,)).fetchone())

    def lookup_submission(self,owner,key,query):
        """Recover an existing owner-scoped submission without creating work."""
        owner=self._owner(owner)
        if not isinstance(key,str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}',key) or not isinstance(query,str) or not query.strip() or len(query)>12000:raise ValueError('invalid request')
        digest=hashlib.sha256(query.encode()).hexdigest()
        with self._db() as c:
            self._expire(c,time.time())
            old=c.execute('SELECT * FROM heavy_request WHERE owner=? AND idem=?',(owner,key)).fetchone()
            if old is None:return None
            if old['digest']!=digest:raise QueueConflict('idempotency conflict')
            return self._view(old)

    def get(self,owner,ident):
        owner=self._owner(owner)
        with self._db() as c:
            self._expire(c,time.time())
            r=c.execute('SELECT * FROM heavy_request WHERE id=? AND owner=?',(ident,owner)).fetchone()
            return self._view(r) if r else None

    def cancel(self,owner,ident):
        owner=self._owner(owner)
        with self._db() as c:
            self._expire(c,time.time())
            c.execute("UPDATE heavy_request SET status='cancelled' WHERE id=? AND owner=? AND status='queued'",(ident,owner))
            r=c.execute('SELECT * FROM heavy_request WHERE id=? AND owner=?',(ident,owner)).fetchone()
            return self._view(r) if r else None

    def register_resource_groups(self,groups,workers):
        """Installer-only, immutable policy for one shared queue custody file.

        A group name and worker identity must be stable across scheduler
        instances. Rebinding or changing a ceiling requires offline migration.
        Registration never confers runtime admission.
        """
        valid=lambda x:isinstance(x,str) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}',x)
        if not isinstance(groups,dict) or not 1<=len(groups)<=16 or any(not valid(g) or type(n) is not int or not 1<=n<=16 for g,n in groups.items()) or not isinstance(workers,dict) or not 1<=len(workers)<=16 or any(not valid(w) or not isinstance(g,str) or g not in groups for w,g in workers.items()):raise ValueError('invalid resource group policy')
        with self._db() as c:
            for group,capacity in groups.items():
                c.execute('INSERT OR IGNORE INTO heavy_resource_group VALUES(?,?)',(group,capacity))
                if c.execute('SELECT capacity FROM heavy_resource_group WHERE name=?',(group,)).fetchone()[0]!=capacity:raise QueueConflict('resource group ceiling mismatch')
            for worker,group in workers.items():
                c.execute('INSERT OR IGNORE INTO heavy_group_worker VALUES(?,?)',(worker,group))
                if c.execute('SELECT group_name FROM heavy_group_worker WHERE worker=?',(worker,)).fetchone()[0]!=group:raise QueueConflict('worker resource group mismatch')
    def resource_group_health(self):
        with self._db() as c:
            self._expire(c,time.time())
            return [dict(r) for r in c.execute("""SELECT g.name,g.capacity,
                count(CASE WHEN q.status IN ('running','hold') THEN 1 END) occupied,
                count(CASE WHEN q.status='hold' THEN 1 END) held
                FROM heavy_resource_group g LEFT JOIN heavy_group_worker w ON w.group_name=g.name
                LEFT JOIN heavy_request q ON q.worker=w.worker AND q.status IN ('running','hold')
                GROUP BY g.name,g.capacity ORDER BY g.name""")]
    def worker_scheduling_state(self,workers):
        """Trusted scheduler-only availability and bounded exploration counters."""
        if not isinstance(workers,(tuple,list)) or not 1<=len(workers)<=16 or len(set(workers))!=len(workers) or any(not isinstance(w,str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}',w) for w in workers):raise ValueError('invalid worker inventory')
        with self._db() as c:
            self._expire(c,time.time())
            result={}
            for worker in workers:
                r=c.execute("""SELECT w.worker,coalesce(e.skipped,0) skipped,coalesce(e.selected,0) selected,
                    EXISTS(SELECT 1 FROM heavy_retired_worker x WHERE x.worker=w.worker) retired,
                    EXISTS(SELECT 1 FROM heavy_request q WHERE q.worker=w.worker AND q.status IN ('running','hold')) occupied
                    FROM heavy_group_worker w LEFT JOIN heavy_worker_exploration e ON e.worker=w.worker WHERE w.worker=?""",(worker,)).fetchone()
                if r is None:raise QueueUnavailable('worker not registered')
                result[worker]=dict(r)
            return result
    def claim(self,worker,*,authorize,allow_dependencies=False,capabilities=None,priority_age_seconds=None,task_id=None,authorize_owner=None,resource_group=None,group_budget=None,exploration_candidates=None):
        if not isinstance(worker,str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}',worker) or authorize(worker) is not True:raise QueueUnavailable('worker not authorized')
        if task_id is not None and (not isinstance(task_id,str) or not re.fullmatch(r'[0-9a-f]{32}',task_id) or not callable(authorize_owner)):raise ValueError('invalid targeted claim')
        if exploration_candidates is not None and (task_id is None or resource_group is None or not isinstance(exploration_candidates,(tuple,list)) or not 1<=len(exploration_candidates)<=16 or any(not isinstance(w,str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}',w) for w in exploration_candidates) or len(set(exploration_candidates))!=len(exploration_candidates) or worker not in exploration_candidates):raise ValueError('invalid exploration candidates')
        if (resource_group is None)!=(group_budget is None) or (resource_group is not None and (not isinstance(resource_group,str) or type(group_budget) is not int or not 0<=group_budget<=16)):raise ValueError('invalid resource group claim')
        if priority_age_seconds is not None and (type(priority_age_seconds) is not int or not 1<=priority_age_seconds<=300):raise ValueError('invalid scheduling age bound')
        with self._db() as c:
            if authorize(worker) is not True:raise QueueUnavailable('worker not authorized')
            now=time.time();self._expire(c,now)
            group=c.execute('SELECT w.group_name,g.capacity FROM heavy_group_worker w JOIN heavy_resource_group g ON g.name=w.group_name WHERE w.worker=?',(worker,)).fetchone()
            if group is not None:
                if resource_group!=group['group_name']:raise QueueUnavailable('resource group binding required')
                occupied=c.execute("SELECT count(*) FROM heavy_request q JOIN heavy_group_worker w ON w.worker=q.worker WHERE w.group_name=? AND q.status IN ('running','hold')",(resource_group,)).fetchone()[0]
                if occupied>=min(group['capacity'],group_budget):return None
            elif resource_group is not None:raise QueueUnavailable('unregistered resource group worker')
            if c.execute('SELECT 1 FROM heavy_retired_worker WHERE worker=?',(worker,)).fetchone():return None
            # A crashed or uncertain worker cannot silently consume another
            # task under the same identity. An operator must reconcile custody.
            if c.execute("SELECT 1 FROM heavy_request WHERE worker=? AND status IN ('running','hold') LIMIT 1",(worker,)).fetchone():return None
            if capabilities is not None and not isinstance(capabilities,WorkerCapabilities):raise ValueError('invalid worker capability declaration')
            labels_json=json.dumps(capabilities.labels if capabilities else ())
            context=capabilities.context_tokens if capabilities else 0
            eligible="""SELECT q.* FROM heavy_request q LEFT JOIN heavy_task_policy policy ON policy.task_id=q.id WHERE q.status='queued'
                AND (policy.task_id IS NULL OR (policy.required_context<=? AND NOT EXISTS (SELECT 1 FROM json_each(policy.capabilities) required WHERE required.value NOT IN (SELECT value FROM json_each(?)))))
                AND NOT EXISTS (SELECT 1 FROM heavy_dependency d JOIN heavy_request p ON p.id=d.predecessor
                    LEFT JOIN heavy_artifact a ON a.task_id=p.id WHERE d.task_id=q.id AND (?=0 OR p.owner<>q.owner OR p.status<>'completed' OR a.ref IS NULL))"""
            args=(context,labels_json,int(allow_dependencies is True))
            if task_id is not None:
                eligible+=' AND q.id=?';args=(*args,task_id)
            if priority_age_seconds is None:
                r=c.execute(eligible+' ORDER BY q.created,q.id LIMIT 1',args).fetchone()
            else:
                # Owner plans are limited to eight nodes. UNION deduplicates paths;
                # walk only same-plan queued descendants, never the archive graph.
                # Once aged, FIFO wins over criticality to bound priority inversion.
                r=c.execute("""WITH RECURSIVE eligible AS ("""+eligible+"""),
                    walk(root,node,depth) AS (
                        SELECT id,id,0 FROM eligible
                        UNION
                        SELECT w.root,d.task_id,w.depth+1 FROM walk w
                        JOIN heavy_dependency d ON d.predecessor=w.node
                        JOIN heavy_request child ON child.id=d.task_id AND child.status='queued'
                        JOIN heavy_plan_node parent ON parent.task_id=w.node
                        JOIN heavy_plan_node next ON next.task_id=child.id AND next.plan_id=parent.plan_id
                        WHERE w.depth<7),
                    critical AS (SELECT root,max(depth) depth,count(DISTINCT node)-1 descendants FROM walk GROUP BY root)
                    SELECT e.* FROM eligible e JOIN critical k ON k.root=e.id
                    ORDER BY CASE WHEN e.created<=? THEN 0 ELSE 1 END,
                        CASE WHEN e.created<=? THEN 0 ELSE k.depth END DESC,
                        CASE WHEN e.created<=? THEN 0 ELSE k.descendants END DESC,
                        e.created,e.id LIMIT 1""",(*args,*([now-priority_age_seconds]*3))).fetchone()
            if not r:return None
            if authorize_owner is not None and authorize_owner(r['owner']) is not True:return None
            if authorize(worker) is not True:raise QueueUnavailable('worker not authorized')
            if r['deadline']<=time.time():return None
            token=secrets.token_hex(32)
            c.execute("UPDATE heavy_request SET status='running',worker=?,claim_hash=? WHERE id=? AND status='queued'",(worker,hashlib.sha256(token.encode()).hexdigest(),r['id']))
            if exploration_candidates is not None:
                for candidate in exploration_candidates:
                    if c.execute('SELECT 1 FROM heavy_group_worker WHERE worker=?',(candidate,)).fetchone() is None:raise QueueUnavailable('unregistered exploration worker')
                    if candidate==worker:
                        c.execute('INSERT INTO heavy_worker_exploration VALUES(?,0,1) ON CONFLICT(worker) DO UPDATE SET skipped=0,selected=selected+1',(candidate,))
                    elif c.execute("SELECT 1 FROM heavy_retired_worker WHERE worker=? UNION SELECT 1 FROM heavy_request WHERE worker=? AND status IN ('running','hold') LIMIT 1",(candidate,candidate)).fetchone() is None:
                        c.execute('INSERT INTO heavy_worker_exploration VALUES(?,1,0) ON CONFLICT(worker) DO UPDATE SET skipped=min(3,skipped+1)',(candidate,))
            return {'task_id':r['id'],'owner':r['owner'],'query':r['query'],'deadline_at':r['deadline'],'claim_token':token}

    def scheduling_inventory(self,*,authorize_owner,priority_age_seconds=30):
        """Trusted scheduler snapshot; contains no prompt, answer or claim token.

        The exact targeted claim repeats dependency/capability/owner checks
        inside its write transaction. This snapshot is never dispatch authority.
        """
        if type(priority_age_seconds) is not int or not 1<=priority_age_seconds<=300:raise ValueError('invalid scheduling age bound')
        with self._db() as c:
            now=time.time();self._expire(c,now)
            rows=c.execute("""WITH RECURSIVE eligible AS (
                SELECT q.id,q.owner,q.created,q.deadline,coalesce(p.required_context,0) required_context,
                    coalesce(p.capabilities,'[]') capabilities,
                    EXISTS(SELECT 1 FROM heavy_dependency d WHERE d.task_id=q.id) has_dependencies
                FROM heavy_request q LEFT JOIN heavy_task_policy p ON p.task_id=q.id
                WHERE q.status='queued' AND NOT EXISTS(SELECT 1 FROM heavy_dependency d
                    JOIN heavy_request pred ON pred.id=d.predecessor LEFT JOIN heavy_artifact a ON a.task_id=pred.id
                    WHERE d.task_id=q.id AND (pred.status<>'completed' OR pred.owner<>q.owner OR a.ref IS NULL))),
                walk(root,node,depth) AS (
                    SELECT id,id,0 FROM eligible UNION
                    SELECT w.root,d.task_id,w.depth+1 FROM walk w JOIN heavy_dependency d ON d.predecessor=w.node
                    JOIN heavy_request child ON child.id=d.task_id AND child.status='queued'
                    JOIN heavy_plan_node parent ON parent.task_id=w.node JOIN heavy_plan_node nxt ON nxt.task_id=child.id AND nxt.plan_id=parent.plan_id
                    WHERE w.depth<7),
                critical AS (SELECT root,max(depth) depth,count(DISTINCT node)-1 descendants FROM walk GROUP BY root)
                SELECT e.*,k.depth,k.descendants FROM eligible e JOIN critical k ON k.root=e.id
                ORDER BY CASE WHEN e.created<=? THEN 0 ELSE 1 END,
                    CASE WHEN e.created<=? THEN 0 ELSE k.depth END DESC,
                    CASE WHEN e.created<=? THEN 0 ELSE k.descendants END DESC,e.created,e.id LIMIT 128""",(now-priority_age_seconds,)*3).fetchall()
            return [{**dict(r),'capabilities':tuple(json.loads(r['capabilities']))} for r in rows if authorize_owner(r['owner']) is True]

    def hold(self,worker,ident,token,*,authorize):
        """Quarantine an uncertain claim immediately; never release or replay it."""
        if authorize(worker) is not True:raise QueueUnavailable('worker not authorized')
        with self._db() as c:
            self._expire(c,time.time())
            r=c.execute('SELECT * FROM heavy_request WHERE id=?',(ident,)).fetchone()
            if not r or r['status'] not in ('running','hold') or r['worker']!=worker or not isinstance(token,str) or not hmac.compare_digest(r['claim_hash'],hashlib.sha256(token.encode()).hexdigest()):raise QueueConflict('claim unavailable')
            c.execute("UPDATE heavy_request SET status='hold' WHERE id=?",(ident,))
            return self._view(c.execute('SELECT * FROM heavy_request WHERE id=?',(ident,)).fetchone())

    def finish(self,worker,ident,token,result,*,authorize,artifact=None):
        if authorize(worker) is not True:raise QueueUnavailable('worker not authorized')
        if not isinstance(result,dict) or set(result)!={'status','answer','artifact_ref','worker_receipt_count','model'} or result['status'] not in ('completed','partial','blocked'):raise ValueError('invalid result')
        answer=result['answer'];ref=result['artifact_ref'];count=result['worker_receipt_count'];model=result['model']
        if not isinstance(answer,str) or len(answer.encode())>65536 or re.search(r'<\s*/?\s*(think|analysis|reasoning)\b',answer,re.I) or not isinstance(ref,str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}',ref) or type(count) is not int or not 0<=count<=128 or not isinstance(model,str) or not model or len(model)>256 or (result['status']=='completed' and (not answer.strip() or count<1)):raise ValueError('invalid result evidence')
        payload=json.dumps(result,ensure_ascii=False,allow_nan=False)
        artifact_payload=None
        if artifact is not None:
            if not isinstance(artifact,dict) or set(artifact)!={'answer','receipts','observations','status','reason'} or artifact['status']!=result['status']:
                raise ValueError('invalid artifact')
            receipts=artifact['receipts']
            if not isinstance(receipts,list) or len(receipts)!=count or any(not isinstance(x,str) or not x or len(x)>256 for x in receipts) or len(set(receipts))!=count:raise ValueError('invalid artifact receipts')
            if artifact['answer']!=answer:raise ValueError('artifact answer mismatch')
            artifact_payload=json.dumps(artifact,ensure_ascii=False,allow_nan=False,sort_keys=True,separators=(',',':'))
            if len(artifact_payload.encode())>524288 or re.search(r'<\s*/?\s*(think|analysis|reasoning)\b',artifact_payload,re.I):raise ValueError('invalid artifact content')
            expected='sha256:'+hashlib.sha256((ident+'\n'+artifact_payload).encode()).hexdigest()
            if ref!=expected:raise ValueError('artifact digest mismatch')
        with self._db() as c:
            if authorize(worker) is not True:raise QueueUnavailable('worker not authorized')
            self._expire(c,time.time())
            r=c.execute('SELECT * FROM heavy_request WHERE id=?',(ident,)).fetchone()
            if not r or r['status']!='running' or r['worker']!=worker or not isinstance(token,str) or not hmac.compare_digest(r['claim_hash'],hashlib.sha256(token.encode()).hexdigest()):raise QueueConflict('claim unavailable')
            if artifact_payload is None:raise ValueError('durable artifact required')
            c.execute('INSERT INTO heavy_artifact(task_id,ref,payload) VALUES(?,?,?)',(ident,ref,artifact_payload))
            c.execute('UPDATE heavy_request SET status=?,result=?,claim_hash=NULL WHERE id=?',(result['status'],payload,ident))
            return self._view(c.execute('SELECT * FROM heavy_request WHERE id=?',(ident,)).fetchone())


    def artifact(self,owner,ident):
        owner=self._owner(owner)
        with self._db() as c:
            r=c.execute('SELECT a.ref,a.payload FROM heavy_artifact a JOIN heavy_request q ON q.id=a.task_id WHERE q.id=? AND q.owner=?',(ident,owner)).fetchone()
            if not r:return None
            expected='sha256:'+hashlib.sha256((ident+'\n'+r['payload']).encode()).hexdigest()
            if not hmac.compare_digest(expected,r['ref']):raise QueueUnavailable('artifact integrity')
            return {'artifact_ref':r['ref'],'artifact':json.loads(r['payload'])}


    def transitions(self,owner,ident):
        owner=self._owner(owner)
        with self._db() as c:
            self._expire(c,time.time())
            if c.execute('SELECT 1 FROM heavy_request WHERE id=? AND owner=?',(ident,owner)).fetchone() is None:return None
            return [dict(row) for row in c.execute('SELECT previous,status,observed_at FROM heavy_transition WHERE task_id=? ORDER BY seq',(ident,))]


    def health(self):
        """Aggregate installer-facing custody health, never prompts or owner IDs."""
        with self._db() as c:
            self._expire(c,time.time())
            states={row['status']:row['n'] for row in c.execute('SELECT status,count(*) AS n FROM heavy_request GROUP BY status')}
            active=sum(states.get(key,0) for key in ('queued','running','hold'))
            retained=sum(states.values())
            return {'states':states,'active':active,'active_limit':self.total,
                    'retained':retained,'retained_limit':self.retained,
                    'accepting_capacity':active<self.total and retained<self.retained,
                    'unresolved_claims':states.get('hold',0)}
