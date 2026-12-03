"""Explicit operator-controlled retirement of a quarantined task.

The trusted verifier must establish durable revocation of the old worker's
physical execution authority and termination of its outstanding effects. An
idle snapshot, missing PID, expired lease or elapsed time alone is insufficient.
No production verifier is installed here. Successful reconciliation cancels,
never requeues, the task and permanently retires its worker identity in this
queue. A replacement worker needs independent installation and admission.
"""
import hashlib
import hmac
import json
import math
import re
import time
from .heavy_task_queue import QueueConflict,QueueUnavailable

_ID=re.compile(r'[A-Za-z0-9_.:-]{1,128}\Z')
_HEX=re.compile(r'[0-9a-f]{64}\Z')

def _canonical(value):return json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False,allow_nan=False)

def _snapshot(c,ident):
    row=c.execute("""SELECT q.id,q.worker,q.claim_hash,q.status,g.group_name,
       (SELECT max(seq) FROM heavy_transition WHERE task_id=q.id) transition_seq
       FROM heavy_request q LEFT JOIN heavy_group_worker g ON g.worker=q.worker WHERE q.id=?""",(ident,)).fetchone()
    if row is None or row['status']!='hold' or not isinstance(row['worker'],str) or not isinstance(row['claim_hash'],str) or not _HEX.fullmatch(row['claim_hash']):raise QueueConflict('held claim unavailable')
    # Bind proof to exact claim without exposing its raw token or digest.
    binding=hashlib.sha256(_canonical(dict(row)).encode()).hexdigest()
    return {'task_id':ident,'worker':row['worker'],'resource_group':row['group_name'],'transition_seq':row['transition_seq'],'claim_binding':binding}

def reconcile_retired_hold(queue,ident,*,operator,authorize,verify_retired):
    if not isinstance(ident,str) or not re.fullmatch(r'[0-9a-f]{32}',ident) or not isinstance(operator,str) or not _ID.fullmatch(operator) or not callable(verify_retired):raise ValueError('invalid reconciliation request')
    def check():
        if authorize(operator) is not True:raise QueueUnavailable('reconciliation not authorized')
    check()
    with queue._db() as c:
        queue._expire(c,time.time());snapshot=_snapshot(c,ident)
        check()
    # External proof may be slow. No database transaction held while obtaining it.
    proof=verify_retired(dict(snapshot))
    fields={'claim_binding','worker','resource_group','observed_at','expires_at','worker_authority_revoked','physical_effects_terminated','proof_ref'}
    def validate(now):
        if not isinstance(proof,dict) or set(proof)!=fields or proof['claim_binding']!=snapshot['claim_binding'] or proof['worker']!=snapshot['worker'] or proof['resource_group']!=snapshot['resource_group'] or proof['worker_authority_revoked'] is not True or proof['physical_effects_terminated'] is not True or not isinstance(proof['proof_ref'],str) or not re.fullmatch(r'sha256:[0-9a-f]{64}',proof['proof_ref']):raise QueueUnavailable('retirement proof invalid')
        a,b=proof['observed_at'],proof['expires_at']
        if type(a) not in (int,float) or type(b) not in (int,float) or not math.isfinite(a) or not math.isfinite(b) or not a<=now<b or not 0<b-a<=30:raise QueueUnavailable('retirement proof stale')
    validate(time.time());check()
    with queue._db() as c:
        check();validate(time.time())
        if _snapshot(c,ident)!=snapshot:raise QueueConflict('held claim changed')
        # Retire identity before releasing group capacity, in the same commit.
        c.execute('INSERT OR IGNORE INTO heavy_retired_worker VALUES(?,?,?)',(snapshot['worker'],time.time(),ident))
        audit={'schema':'heavy-hold-retirement.v1','claim':snapshot,'operator':operator,'proof':proof,'reconciled_at':time.time()}
        raw=_canonical(audit);digest=hashlib.sha256(raw.encode()).hexdigest()
        c.execute('INSERT INTO heavy_hold_reconciliation VALUES(?,?,?)',(ident,digest,raw))
        c.execute("UPDATE heavy_request SET status='cancelled',claim_hash=NULL WHERE id=? AND status='hold'",(ident,))
        queue._expire(c,time.time());check();validate(time.time())
        return {'task_id':ident,'status':'cancelled','worker_retired':True,'reconciliation_sha256':digest}
