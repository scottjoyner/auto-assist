"""Authenticated, bounded delivery from a private inbox to a graph-writer boundary.

The caller owns both admission callbacks and a separately provisioned transport
key. Pending batches are immutable until an exact destination ACK is committed.
This module does not select or modify the production graph backend.
"""
import hashlib
import hmac
import json
import os
import re
import sqlite3
import stat
import time
from .heavy_graph_inbox import ExecutionProjectionInbox
from .heavy_task_queue import QueueUnavailable

_HEX=re.compile(r'[0-9a-f]{64}\Z')

def _canonical(value):
    return json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False,allow_nan=False)

def _mac(key,domain,value):
    return hmac.new(key,(domain+'\n'+_canonical(value)).encode(),hashlib.sha256).hexdigest()

def _envelope(key,domain,payload):
    return {'payload':payload,'mac':_mac(key,domain,payload)}

def _open(key,domain,value):
    if not isinstance(value,dict) or set(value)!={'payload','mac'} or not isinstance(value['payload'],dict) or not isinstance(value['mac'],str) or not _HEX.fullmatch(value['mac']):raise QueueUnavailable('invalid signed envelope')
    try:raw=_canonical(value['payload']).encode()
    except (ValueError,TypeError,RecursionError,UnicodeError) as exc:raise QueueUnavailable('invalid signed payload') from exc
    if len(raw)>131072 or not hmac.compare_digest(value['mac'],_mac(key,domain,value['payload'])):raise QueueUnavailable('signed envelope integrity')
    return value['payload']

class GraphDelivery:
    @classmethod
    def open_readonly(cls,inbox,*,destination,key,authorize):
        """Bind an existing delivery cursor without creating or modifying it."""
        if not isinstance(inbox,ExecutionProjectionInbox) or not isinstance(destination,str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}',destination) or not isinstance(key,bytes) or len(key)<32 or hmac.compare_digest(key,inbox.key) or not callable(authorize):raise ValueError('invalid read-only delivery configuration')
        self=cls.__new__(cls);self.inbox=inbox;self.destination=destination;self.key=key;self.authorize=authorize
        self.binding=_mac(key,'heavy-delivery-binding.v1',{'source':inbox.binding,'destination':destination})
        self._check();inbox._check();inbox._parent()
        p=inbox.path.lstat()
        if not stat.S_ISREG(p.st_mode) or p.st_uid!=os.geteuid() or p.st_mode&0o077 or p.st_nlink!=1:raise QueueUnavailable('invalid read-only delivery database custody')
        c=sqlite3.connect(inbox.path.as_uri()+'?mode=ro',uri=True,timeout=3,isolation_level=None)
        c.row_factory=sqlite3.Row
        try:
            c.execute('PRAGMA query_only=ON');c.execute('BEGIN')
            inbox._checkpoint(c);inbox._retention(c);self._state(c)
            self._check();inbox._check()
            c.commit()
        except BaseException:
            c.rollback();raise
        finally:c.close()
        return self

    def __init__(self,inbox,*,destination,key,authorize):
        if not isinstance(inbox,ExecutionProjectionInbox) or not isinstance(destination,str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}',destination) or not isinstance(key,bytes) or len(key)<32 or hmac.compare_digest(key,inbox.key):raise ValueError('invalid delivery configuration')
        self.inbox=inbox;self.destination=destination;self.key=key;self.authorize=authorize
        self.binding=_mac(key,'heavy-delivery-binding.v1',{'source':inbox.binding,'destination':destination})
        self._check()
        with inbox._db() as c:
            inbox._checkpoint(c)
            c.execute('''CREATE TABLE IF NOT EXISTS inbox_delivery (destination TEXT PRIMARY KEY,binding TEXT NOT NULL,cursor INTEGER NOT NULL,pending TEXT)''')
            if inbox._retention(c)['through'] and c.execute('SELECT 1 FROM inbox_delivery WHERE destination=?',(destination,)).fetchone() is None:raise QueueUnavailable('new destination requires archived bootstrap')
            c.execute('INSERT OR IGNORE INTO inbox_delivery VALUES(?,?,0,NULL)',(destination,self.binding))
            self._state(c);self._check()
    def _check(self):
        if self.authorize(self.inbox.owner,self.destination) is not True:raise QueueUnavailable('delivery not authorized')
    def _state(self,c):
        self.inbox._checkpoint(c)
        r=c.execute('SELECT * FROM inbox_delivery WHERE destination=?',(self.destination,)).fetchone()
        if r is None or not isinstance(r['binding'],str) or not hmac.compare_digest(r['binding'],self.binding) or type(r['cursor']) is not int or not self.inbox._retention(c)['through']<=r['cursor']<=self.inbox._checkpoint(c)['event_count']:raise QueueUnavailable('delivery binding or cursor mismatch')
        return r
    def pending(self,*,limit=50):
        if type(limit) is not int or not 1<=limit<=100:raise ValueError('invalid delivery limit')
        self._check()
        with self.inbox._db() as c:
            r=self._state(c)
            if r['pending'] is not None:
                envelope=json.loads(r['pending']);payload=_open(self.key,'heavy-graph-batch.v1',envelope)
                if payload.get('binding')!=self.binding or payload.get('after')!=r['cursor']:raise QueueUnavailable('pending batch mismatch')
                self._check();return envelope
            rows=c.execute('SELECT seq,payload FROM inbox_event WHERE seq>? ORDER BY seq LIMIT ?',(r['cursor'],limit)).fetchall()
            if not rows:
                if r['cursor']!=self.inbox._checkpoint(c)['event_count']:raise QueueUnavailable('missing staged events')
                self._check();return None
            events=[json.loads(x['payload']) for x in rows]
            for event in events:ExecutionProjectionInbox._event(event)
            if [x['seq'] for x in rows]!=list(range(r['cursor']+1,r['cursor']+1+len(rows))):raise QueueUnavailable('staged event sequence gap')
            payload={'binding':self.binding,'after':r['cursor'],'through':rows[-1]['seq'],'events':events}
            envelope=_envelope(self.key,'heavy-graph-batch.v1',payload)
            _open(self.key,'heavy-graph-batch.v1',envelope)
            c.execute('UPDATE inbox_delivery SET pending=? WHERE destination=?',(_canonical(envelope),self.destination));self._check()
            return envelope
    def acknowledge(self,ack):
        self._check();value=_open(self.key,'heavy-graph-ack.v1',ack)
        with self.inbox._db() as c:
            r=self._state(c)
            if r['pending'] is None:raise QueueUnavailable('no pending batch')
            batch=json.loads(r['pending']);payload=_open(self.key,'heavy-graph-batch.v1',batch)
            expected={'binding':self.binding,'batch_mac':batch['mac'],'through':payload['through'],'event_count':len(payload['events']),'status':'committed'}
            if type(value.get('through')) is not int or type(value.get('event_count')) is not int or value!=expected:raise QueueUnavailable('destination acknowledgement mismatch')
            c.execute('UPDATE inbox_delivery SET cursor=?,pending=NULL WHERE destination=?',(payload['through'],self.destination));self._check()
            return {'status':'committed','cursor':payload['through'],'delivered':len(payload['events'])}
    def tick(self,deliver,*,limit=50,seconds=10):
        if type(seconds) not in (int,float) or not 0<seconds<=30:raise ValueError('invalid delivery deadline')
        deadline=time.monotonic()+seconds;batch=self.pending(limit=limit)
        if batch is None:return {'status':'idle','delivered':0}
        self._check();remaining=deadline-time.monotonic()
        if remaining<=0:raise QueueUnavailable('delivery deadline')
        ack=deliver(batch,remaining)
        if time.monotonic()>deadline:raise QueueUnavailable('delivery deadline')
        return self.acknowledge(ack)


def accept_graph_batch(batch,*,key,binding,authorize,commit):
    """Destination adapter. commit must atomically persist batch + graph effects.

    commit receives the exact batch digest and validated payload, returns True
    only after durable commit (or exact replay). A process-local successful
    response, SQL row count, or model claim is not a destination receipt.
    """
    if not isinstance(key,bytes) or len(key)<32 or not isinstance(binding,str) or not _HEX.fullmatch(binding):raise ValueError('invalid destination configuration')
    if authorize(binding) is not True:raise QueueUnavailable('destination not authorized')
    payload=_open(key,'heavy-graph-batch.v1',batch)
    if set(payload)!={'binding','after','through','events'} or payload['binding']!=binding or type(payload['after']) is not int or payload['after']<0 or type(payload['through']) is not int or not isinstance(payload['events'],list) or not 1<=len(payload['events'])<=100 or payload['through']!=payload['after']+len(payload['events']):raise QueueUnavailable('invalid graph batch')
    events=payload['events']
    for event in events:ExecutionProjectionInbox._event(event)
    if len({e['event_id'] for e in events})!=len(events):raise QueueUnavailable('duplicate graph event')
    if authorize(binding) is not True or commit(batch['mac'],payload) is not True or authorize(binding) is not True:raise QueueUnavailable('destination commit unconfirmed')
    return _envelope(key,'heavy-graph-ack.v1',{'binding':binding,'batch_mac':batch['mac'],'through':payload['through'],'event_count':len(events),'status':'committed'})