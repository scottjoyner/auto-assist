"""Owner-authorized bounded DAGs over the existing heavy queue.

Plans contain read-only task text, not runtime grants, tools, or execution
commands. All children and dependencies are committed together. A failed or
uncertain predecessor is never treated as successful work. No automatic retry.
"""
import hashlib
import hmac
import json
import re
import time
import uuid
from .heavy_task_queue import QueueConflict,QueueUnavailable
from .heavy_worker_loop import ReadTool
from .heavy_capability import WorkerCapabilities

_LABEL=re.compile(r'[A-Za-z][A-Za-z0-9_-]{0,31}\Z')
_TERMINAL={'completed','partial','blocked','cancelled','expired'}

def _canonical(value):return json.dumps(value,ensure_ascii=False,allow_nan=False,sort_keys=True,separators=(',',':'))

def validate_plan(nodes):
    if not isinstance(nodes,list) or not 1<=len(nodes)<=8:raise ValueError('invalid plan size')
    names=set();normalized=[]
    for n in nodes:
        if not isinstance(n,dict) or set(n)!={'name','query','depends_on'} or not isinstance(n['name'],str) or not _LABEL.fullmatch(n['name']) or n['name'] in names or not isinstance(n['query'],str) or not n['query'].strip() or len(n['query'])>12000 or not isinstance(n['depends_on'],list) or any(not isinstance(x,str) or not _LABEL.fullmatch(x) for x in n['depends_on']) or len(set(n['depends_on']))!=len(n['depends_on']):raise ValueError('invalid plan node')
        names.add(n['name']);normalized.append({'name':n['name'],'query':n['query'],'depends_on':sorted(n['depends_on'])})
    if any(not set(n['depends_on'])<=names or n['name'] in n['depends_on'] for n in normalized):raise ValueError('unknown or self dependency')
    pending={n['name']:set(n['depends_on']) for n in normalized};done=set()
    while pending:
        ready={k for k,v in pending.items() if v<=done}
        if not ready:raise ValueError('cyclic plan')
        done|=ready
        for k in ready:del pending[k]
    return sorted(normalized,key=lambda n:n['name'])

class HeavyTaskPlans:
    def __init__(self,queue,*,authorize_owner):
        self.queue=queue;self.authorize_owner=authorize_owner
    def _owner(self,owner):
        owner=self.queue._owner(owner)
        if self.authorize_owner(owner) is not True:raise QueueUnavailable('plan owner not authorized')
        return owner
    def submit(self,owner,key,nodes,*,ready,original_digest=None,planner_receipt=None,requirements=None):
        owner=self._owner(owner);nodes=validate_plan(nodes)
        if not isinstance(key,str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}',key):raise ValueError('invalid plan key')
        if (original_digest is None)!=(planner_receipt is None) or (original_digest is not None and (not isinstance(original_digest,str) or not re.fullmatch(r'[0-9a-f]{64}',original_digest) or not isinstance(planner_receipt,str) or not planner_receipt or len(planner_receipt)>256)):
            raise ValueError('invalid plan provenance')
        requirements={} if requirements is None else requirements
        if not isinstance(requirements,dict) or not set(requirements)<={n['name'] for n in nodes} or any(not isinstance(v,WorkerCapabilities) for v in requirements.values()):raise ValueError('invalid installer capability policy')
        policy={name:{'labels':v.labels,'context_tokens':v.context_tokens} for name,v in requirements.items()}
        # Preserve historical plan digests when no policy is specified.
        digest=hashlib.sha256(_canonical({'nodes':nodes,'requirements':policy} if policy else nodes).encode()).hexdigest()
        with self.queue._db() as c:
            self._owner(owner);now=time.time();self.queue._expire(c,now)
            old=c.execute('SELECT id,digest FROM heavy_plan WHERE owner=? AND idem=?',(owner,key)).fetchone()
            if old:
                origin=c.execute('SELECT original_digest FROM heavy_plan_origin WHERE plan_id=?',(old['id'],)).fetchone()
                if original_digest is not None:
                    if origin is None or not hmac.compare_digest(origin['original_digest'],original_digest):raise QueueConflict('original request conflict')
                elif origin is not None or not hmac.compare_digest(old['digest'],digest):raise QueueConflict('plan idempotency conflict')
                return self._view(c,owner,old['id'])
            if ready() is not True:raise QueueUnavailable('plan capacity unavailable')
            self._owner(owner)
            count=len(nodes)
            if c.execute("SELECT count(*) FROM heavy_request WHERE owner=? AND status IN ('queued','running','hold')",(owner,)).fetchone()[0]+count>self.queue.limit or c.execute("SELECT count(*) FROM heavy_request WHERE status IN ('queued','running','hold')").fetchone()[0]+count>self.queue.total or c.execute('SELECT count(*) FROM heavy_request').fetchone()[0]+count>self.queue.retained:raise QueueUnavailable('plan capacity')
            ident=uuid.uuid4().hex;ids={n['name']:uuid.uuid4().hex for n in nodes}
            now=time.time();deadline=now+self.queue.ttl
            c.execute('INSERT INTO heavy_plan VALUES(?,?,?,?,?,?)',(ident,owner,key,digest,now,deadline))
            if original_digest is not None:c.execute('INSERT INTO heavy_plan_origin VALUES(?,?,?)',(ident,original_digest,planner_receipt))
            for n in nodes:
                task=ids[n['name']];query=n['query'];idem='plan:'+ident+':'+n['name']
                c.execute("INSERT INTO heavy_request(id,owner,idem,digest,query,status,created,deadline) VALUES(?,?,?,?,?,'queued',?,?)",(task,owner,idem,hashlib.sha256(query.encode()).hexdigest(),query,now,deadline))
                c.execute('INSERT INTO heavy_plan_node VALUES(?,?,?)',(ident,n['name'],task))
                if n['name'] in requirements:
                    requirement=requirements[n['name']]
                    c.execute('INSERT INTO heavy_task_policy VALUES(?,?,?)',(task,requirement.context_tokens,json.dumps(requirement.labels)))
            for n in nodes:
                for dep in n['depends_on']:c.execute('INSERT INTO heavy_dependency VALUES(?,?)',(ids[n['name']],ids[dep]))
            self._owner(owner)
            return self._view(c,owner,ident)
    def lookup_original(self,owner,key,digest):
        owner=self._owner(owner)
        with self.queue._db() as c:
            self.queue._expire(c,time.time())
            row=c.execute('SELECT p.id,o.original_digest FROM heavy_plan p LEFT JOIN heavy_plan_origin o ON o.plan_id=p.id WHERE p.owner=? AND p.idem=?',(owner,key)).fetchone()
            if row is None:return None
            if row['original_digest'] is None or not hmac.compare_digest(row['original_digest'],digest):raise QueueConflict('original request conflict')
            result=self._view(c,owner,row['id']);self._owner(owner);return result
    def _view(self,c,owner,ident):
        plan=c.execute('SELECT id,created,deadline FROM heavy_plan WHERE id=? AND owner=?',(ident,owner)).fetchone()
        if plan is None:return None
        rows=c.execute('SELECT n.name,q.* FROM heavy_plan_node n JOIN heavy_request q ON q.id=n.task_id WHERE n.plan_id=? AND q.owner=? ORDER BY n.name',(ident,owner)).fetchall()
        nodes=[]
        for r in rows:
            deps=[x['name'] for x in c.execute('SELECT n.name FROM heavy_dependency d JOIN heavy_plan_node n ON n.task_id=d.predecessor WHERE d.task_id=? ORDER BY n.name',(r['id'],))]
            nodes.append({'name':r['name'],'depends_on':deps,**self.queue._view(r)})
        states={n['status'] for n in nodes}
        status='hold' if 'hold' in states else 'completed' if states=={'completed'} else 'partial' if states<=_TERMINAL else 'running' if 'running' in states or 'completed' in states else 'queued'
        return {'plan_id':ident,'status':status,'created_at':plan['created'],'deadline_at':plan['deadline'],'nodes':nodes}
    def get(self,owner,ident):
        owner=self._owner(owner)
        with self.queue._db() as c:
            self.queue._expire(c,time.time());result=self._view(c,owner,ident);self._owner(owner);return result
    def cancel(self,owner,ident):
        owner=self._owner(owner)
        with self.queue._db() as c:
            self.queue._expire(c,time.time());c.execute("UPDATE heavy_request SET status='cancelled' WHERE owner=? AND status='queued' AND id IN (SELECT task_id FROM heavy_plan_node WHERE plan_id IN (SELECT id FROM heavy_plan WHERE id=? AND owner=?))",(owner,ident,owner));self._owner(owner);return self._view(c,owner,ident)
    def dependency_tool(self,owner,task_id):
        owner=self._owner(owner)
        def read():
            self._owner(owner)
            with self.queue._db() as c:
                task=c.execute('SELECT id FROM heavy_request WHERE id=? AND owner=?',(task_id,owner)).fetchone()
                if task is None:raise QueueUnavailable('dependency task unavailable')
                rows=c.execute('''SELECT q.id,q.owner,q.status,q.result,n.name,a.ref,a.payload FROM heavy_dependency d JOIN heavy_request q ON q.id=d.predecessor JOIN heavy_plan_node n ON n.task_id=q.id LEFT JOIN heavy_artifact a ON a.task_id=q.id WHERE d.task_id=? ORDER BY n.name''',(task_id,)).fetchall()
                results=[]
                for r in rows:
                    if r['owner']!=owner or r['status']!='completed' or not isinstance(r['payload'],str) or not isinstance(r['ref'],str):raise QueueUnavailable('dependency not complete')
                    digest='sha256:'+hashlib.sha256((r['id']+'\n'+r['payload']).encode()).hexdigest();artifact=json.loads(r['payload']);summary=json.loads(r['result'])
                    if not hmac.compare_digest(digest,r['ref']) or summary['artifact_ref']!=digest or artifact['answer']!=summary['answer'] or artifact['status']!='completed':raise QueueUnavailable('dependency artifact mismatch')
                    results.append({'name':r['name'],'artifact_ref':digest,'answer':summary['answer']})
                data={'predecessors':results,'semantics':'completed predecessor outputs, not independent truth'}
                if len(json.dumps(data,allow_nan=False).encode())>32768:raise QueueUnavailable('dependency evidence exceeds budget')
                self._owner(owner);return data
        # No tool on standalone tasks or root nodes. This lookup is owner scoped.
        with self.queue._db() as c:
            found=c.execute('SELECT 1 FROM heavy_dependency d JOIN heavy_request q ON q.id=d.task_id WHERE q.id=? AND q.owner=? LIMIT 1',(task_id,owner)).fetchone()
        return ReadTool('Read verified predecessor artifacts',read,required=True) if found else None
