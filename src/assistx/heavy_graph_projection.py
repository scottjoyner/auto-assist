"""Bounded owner-scoped transition export, not a graph writer or dispatch grant.

The durable queue transition log is the source of truth. A separate authorized
projector can consume these events using the stable event ID as an idempotency
key and persist its cursor only after destination acknowledgement. No prompt,
answer, raw receipt, owner login or claim token is exported. The HMAC key must
be stable, private, and unique to the destination's owner namespace.
"""
import hashlib
import hmac
import json
import math
import re
from .heavy_task_queue import QueueUnavailable

_STATES={'queued','running','completed','partial','blocked','hold','expired','cancelled'}
_TERMINAL={'completed','partial','blocked'}

# CROSS JOIN preserves the bounded owner-index range scan before fetching rows.
_PAGE_SQL="""SELECT t.seq,t.task_id,t.previous,t.status,t.observed_at,q.owner
    FROM heavy_transition_owner o CROSS JOIN heavy_transition t ON t.seq=o.seq
    CROSS JOIN heavy_request q ON q.id=t.task_id
    WHERE o.owner=? AND o.seq>? ORDER BY o.seq LIMIT ?"""

def _object(raw,limit):
    if not isinstance(raw,str) or len(raw.encode())>limit:raise QueueUnavailable('invalid stored evidence')
    try:
        value=json.loads(raw,parse_constant=lambda _: (_ for _ in ()).throw(ValueError('nonfinite')))
    except (ValueError,TypeError,RecursionError) as exc:raise QueueUnavailable('invalid stored evidence') from exc
    if not isinstance(value,dict):raise QueueUnavailable('invalid stored evidence')
    return value

def export_transition_page(queue,owner,*,after,limit,authorize,key):
    if type(after) is not int or after<0 or type(limit) is not int or not 1<=limit<=100 or not isinstance(key,bytes) or len(key)<32:raise ValueError('invalid export policy')
    owner=queue._owner(owner)
    def check():
        if authorize(owner) is not True:raise QueueUnavailable('projection not authorized')
    def tag(kind,value):return hmac.new(key,(kind+'\n'+owner+'\n'+value).encode(),hashlib.sha256).hexdigest()
    check()
    with queue._read_snapshot() as c:
        rows=c.execute(_PAGE_SQL,(owner,after,limit+1)).fetchall()
        events=[]
        for row in rows[:limit]:
            check()
            if row['owner']!=owner or type(row['seq']) is not int or row['seq']<=after or type(row['observed_at']) not in (int,float):raise QueueUnavailable('invalid owner transition index')
            if row['status'] not in _STATES or (row['previous'] is not None and row['previous'] not in _STATES) or not math.isfinite(row['observed_at']):raise QueueUnavailable('invalid transition evidence')
            ident=row['task_id'];seq=row['seq']
            if not isinstance(ident,str) or not re.fullmatch('[0-9a-f]{32}',ident):raise QueueUnavailable('invalid transition identity')
            event={'schema':'heavy-execution-transition.v1','event_id':tag('event',ident+':'+str(seq)),'task_ref':tag('task',ident),'previous':row['previous'],'status':row['status'],'observed_at':row['observed_at']}
            if row['status'] in _TERMINAL:
                row_evidence=c.execute('SELECT q.result,a.ref,a.payload FROM heavy_request q JOIN heavy_artifact a ON a.task_id=q.id WHERE q.id=? AND q.owner=? AND length(CAST(a.payload AS BLOB))<=524288 AND length(CAST(q.result AS BLOB))<=262144',(ident,owner)).fetchone()
                if row_evidence is None:raise QueueUnavailable('artifact missing or oversized')
                if not isinstance(row_evidence['payload'],str) or not isinstance(row_evidence['ref'],str):raise QueueUnavailable('artifact missing')
                digest='sha256:'+hashlib.sha256((ident+'\n'+row_evidence['payload']).encode()).hexdigest()
                if not hmac.compare_digest(digest,row_evidence['ref']):raise QueueUnavailable('artifact integrity')
                result=_object(row_evidence['result'],262144);artifact=_object(row_evidence['payload'],524288)
                count=result.get('worker_receipt_count')
                if result.get('artifact_ref')!=digest or result.get('status')!=row['status'] or artifact.get('status')!=row['status'] or type(count) is not int or not isinstance(artifact.get('receipts'),list) or not 0<=count<=128 or count!=len(artifact['receipts']) or (row['status']=='completed' and count==0) or artifact.get('answer')!=result.get('answer'):raise QueueUnavailable('artifact result mismatch')
                event.update(artifact_ref=tag('artifact',digest),worker_receipt_count=count)
            if row['previous']=='hold' and row['status']=='cancelled':
                retirement=c.execute('SELECT digest reconciliation_digest,payload reconciliation_payload FROM heavy_hold_reconciliation WHERE task_id=? AND length(CAST(payload AS BLOB))<=32768',(ident,)).fetchone()
                if retirement is None:raise QueueUnavailable('missing or oversized hold reconciliation')
                if not isinstance(retirement['reconciliation_payload'],str) or not isinstance(retirement['reconciliation_digest'],str):raise QueueUnavailable('missing hold reconciliation')
                digest=hashlib.sha256(retirement['reconciliation_payload'].encode()).hexdigest()
                if not hmac.compare_digest(digest,retirement['reconciliation_digest']):raise QueueUnavailable('hold reconciliation integrity')
                audit=_object(retirement['reconciliation_payload'],32768)
                if audit.get('schema')!='heavy-hold-retirement.v1' or (audit['claim'].get('task_id') if isinstance(audit.get('claim'),dict) else None)!=ident or (audit['proof'].get('worker_authority_revoked') if isinstance(audit.get('proof'),dict) else None) is not True or (audit['proof'].get('physical_effects_terminated') if isinstance(audit.get('proof'),dict) else None) is not True:raise QueueUnavailable('hold reconciliation invalid')
                event['retirement_ref']=tag('retirement',digest)
            events.append(event)
        next_after=rows[min(len(rows),limit)-1]['seq'] if rows else after
        check()
    return {'events':events,'next_after':next_after,'has_more':len(rows)>limit,'delivery':'requires_idempotent_destination_ack'}
