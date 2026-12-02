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

def export_transition_page(queue,owner,*,after,limit,authorize,key):
    if type(after) is not int or after<0 or type(limit) is not int or not 1<=limit<=100 or not isinstance(key,bytes) or len(key)<32:raise ValueError('invalid export policy')
    owner=queue._owner(owner)
    def check():
        if authorize(owner) is not True:raise QueueUnavailable('projection not authorized')
    def tag(kind,value):return hmac.new(key,(kind+'\n'+owner+'\n'+value).encode(),hashlib.sha256).hexdigest()
    check()
    with queue._db() as c:
        rows=c.execute('''SELECT t.seq,t.task_id,t.previous,t.status,t.observed_at,q.result,a.ref,a.payload,h.digest reconciliation_digest,h.payload reconciliation_payload
            FROM heavy_transition t JOIN heavy_request q ON q.id=t.task_id
            LEFT JOIN heavy_artifact a ON a.task_id=q.id
            LEFT JOIN heavy_hold_reconciliation h ON h.task_id=q.id
            WHERE q.owner=? AND t.seq>? ORDER BY t.seq LIMIT ?''',(owner,after,limit+1)).fetchall()
        events=[]
        for row in rows[:limit]:
            if row['status'] not in _STATES or (row['previous'] is not None and row['previous'] not in _STATES) or not math.isfinite(row['observed_at']):raise QueueUnavailable('invalid transition evidence')
            ident=row['task_id'];seq=row['seq']
            if not isinstance(ident,str) or not re.fullmatch('[0-9a-f]{32}',ident):raise QueueUnavailable('invalid transition identity')
            event={'schema':'heavy-execution-transition.v1','event_id':tag('event',ident+':'+str(seq)),'task_ref':tag('task',ident),'previous':row['previous'],'status':row['status'],'observed_at':row['observed_at']}
            if row['status'] in _TERMINAL:
                if not isinstance(row['payload'],str) or not isinstance(row['ref'],str):raise QueueUnavailable('artifact missing')
                digest='sha256:'+hashlib.sha256((ident+'\n'+row['payload']).encode()).hexdigest()
                if not hmac.compare_digest(digest,row['ref']):raise QueueUnavailable('artifact integrity')
                result=json.loads(row['result']);artifact=json.loads(row['payload'])
                count=result.get('worker_receipt_count')
                if result.get('artifact_ref')!=digest or result.get('status')!=row['status'] or artifact.get('status')!=row['status'] or type(count) is not int or count!=len(artifact['receipts']):raise QueueUnavailable('artifact result mismatch')
                event.update(artifact_ref=tag('artifact',digest),worker_receipt_count=count)
            if row['previous']=='hold' and row['status']=='cancelled':
                if not isinstance(row['reconciliation_payload'],str) or not isinstance(row['reconciliation_digest'],str):raise QueueUnavailable('missing hold reconciliation')
                digest=hashlib.sha256(row['reconciliation_payload'].encode()).hexdigest()
                if not hmac.compare_digest(digest,row['reconciliation_digest']):raise QueueUnavailable('hold reconciliation integrity')
                audit=json.loads(row['reconciliation_payload'])
                if audit.get('schema')!='heavy-hold-retirement.v1' or audit.get('claim',{}).get('task_id')!=ident or audit.get('proof',{}).get('worker_authority_revoked') is not True or audit.get('proof',{}).get('physical_effects_terminated') is not True:raise QueueUnavailable('hold reconciliation invalid')
                event['retirement_ref']=tag('retirement',digest)
            events.append(event)
        next_after=rows[min(len(rows),limit)-1]['seq'] if rows else after
        check()
    return {'events':events,'next_after':next_after,'has_more':len(rows)>limit,'delivery':'requires_idempotent_destination_ack'}
