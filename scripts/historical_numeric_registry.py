"""Bounded local historical checkpoint registry, not distributed consensus.

Use a new private directory on a local filesystem. External trusted head pins
are required for every read and append. No source signatures or rollback-proof
head authority are provisioned here. Never open a production database.
"""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import sys

from historical_numeric_subgraph import (canonical_archive,canonical_parse,sha,require,digest,
    validate_base_checkpoint,receive_packet,reconcile_checkpoints)

GENESIS='0'*64
MAX_VERSIONS=128


def connect(path,mode='ro'):
    p=Path(path).resolve(strict=True)
    c=sqlite3.connect(p.as_uri()+'?mode='+mode,uri=True,timeout=5,isolation_level=None)
    if mode=='rw':c.execute('PRAGMA synchronous=FULL')
    else:c.execute('PRAGMA query_only=ON')
    return c


def create(path):
    p=Path(path)
    fd=os.open(p,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600);os.close(fd)
    with closing(connect(p,'rw')) as c:
        c.execute('CREATE TABLE versions(seq INTEGER PRIMARY KEY, version_id TEXT NOT NULL UNIQUE, event BLOB NOT NULL, event_sha256 TEXT NOT NULL UNIQUE, packet BLOB NOT NULL, checkpoint BLOB NOT NULL, reconciliation BLOB NOT NULL)')
    return GENESIS


def scan(c,head):
    require(digest(head),'registry head pin')
    require(c.execute('PRAGMA quick_check').fetchone()==('ok',),'registry integrity')
    rows=c.execute('SELECT seq,version_id,event,event_sha256,packet,checkpoint,reconciliation FROM versions ORDER BY seq LIMIT ?', (MAX_VERSIONS+1,)).fetchall()
    require(len(rows)<=MAX_VERSIONS,'registry capacity')
    last=GENESIS;versions={};pairs=set()
    for seq,vid,raw,pin,packet,cp,reconciliation in rows:
        e=canonical_parse(raw,pin);require(set(e)=={'schema','seq','previous','version_id','version'} and e['schema']=='eapr.historical_registry_event.v1'
             and type(e['seq']) is int and seq==e['seq']==len(versions)+1 and e['previous']==last and e['version_id']==vid,'registry chain')
        v=e['version'];require(type(v) is dict and set(v)=={'schema','kind','parents','packet_sha256','checkpoint_sha256','reconciliation_sha256','historical_only','production_admission'}
            and v['schema']=='eapr.historical_registry_version.v1' and v['historical_only'] is True and v['production_admission'] is False
            and sha(canonical_archive(v))==vid and vid not in versions,'version identity')
        parents=v['parents'];require(type(parents) is list and len(parents)<=16 and all(type(p) is str and p in versions for p in parents)
             and parents==sorted(set(parents)) and ((v['kind']=='root' and not parents) or (v['kind']=='merge' and parents)),'version ancestry')
        b,checkpoint=validate_base_checkpoint(packet,v['packet_sha256'],cp,v['checkpoint_sha256'])
        rec=canonical_parse(reconciliation,v['reconciliation_sha256'])
        if v['kind']=='root':require(rec=={},'root reconciliation')
        else:
            expected=sorted([[versions[p]['packet_sha256'],versions[p]['checkpoint_sha256']] for p in parents])
            require(rec.get('parent_pins')==expected and rec.get('base_count')==len(parents),'merge parent binding')
        pair=(v['packet_sha256'],v['checkpoint_sha256']);require(pair not in pairs,'duplicate base identity');pairs.add(pair)
        versions[vid]={**v,'packet':packet,'checkpoint':cp,'reconciliation':rec,'event_sha256':pin}
        last=pin
    require(last==head,'registry head mismatch or stale state')
    return versions


def inspect(path,head):
    with closing(connect(path)) as c:
        c.execute('BEGIN');versions=scan(c,head)
    return dict(head=head,versions=[dict(id=vid,**{k:x[k] for k in ('kind','parents','packet_sha256','checkpoint_sha256','event_sha256','reconciliation')}) for vid,x in versions.items()])


def append_verified(path,head,packet,packet_pin,checkpoint,parents,rec):
    cp=canonical_archive(checkpoint);cpin=sha(cp);validate_base_checkpoint(packet,packet_pin,cp,cpin)
    rb=canonical_archive(rec)
    v=dict(schema='eapr.historical_registry_version.v1',kind='merge' if parents else 'root',parents=sorted(parents),
           packet_sha256=packet_pin,checkpoint_sha256=cpin,reconciliation_sha256=sha(rb),historical_only=True,production_admission=False)
    vid=sha(canonical_archive(v))
    with closing(connect(path,'rw')) as c:
        c.execute('BEGIN IMMEDIATE')
        try:
            versions=scan(c,head)
            require(len(parents)==len(set(parents)) and all(p in versions for p in parents),'unknown parents')
            if vid in versions:
                c.rollback();return dict(version_id=vid,head=head,inserted=False)
            require(not any(x['packet_sha256']==packet_pin and x['checkpoint_sha256']==cpin for x in versions.values()),'duplicate base identity with different ancestry')
            require(len(versions)<MAX_VERSIONS,'registry capacity')
            seq=len(versions)+1;e=canonical_archive(dict(schema='eapr.historical_registry_event.v1',seq=seq,previous=head,version_id=vid,version=v));tip=sha(e)
            c.execute('INSERT INTO versions VALUES(?,?,?,?,?,?,?)',(seq,vid,e,tip,packet,cp,rb))
            scan(c,tip);c.commit()
            return dict(version_id=vid,head=tip,inserted=True)
        except Exception:c.rollback();raise


def add_root(path,head,packet,pin,receiver):
    # Validate the external head before expensive native computation, and
    # recheck it under the append transaction to reject concurrent stale writers.
    inspect(path,head)
    result=receive_packet(packet,pin,receiver,include_checkpoint=True)
    return append_verified(path,head,packet,pin,result['checkpoint'],[],{})


def merge(path,head,target,pin,parents,receiver):
    require(type(parents) is list and 1<=len(parents)<=16 and all(digest(p) for p in parents) and len(set(parents))==len(parents),'merge parents')
    with closing(connect(path)) as c:
        c.execute('BEGIN');versions=scan(c,head);require(all(p in versions for p in parents),'unknown parents')
        bases=[(versions[p]['packet'],versions[p]['packet_sha256'],versions[p]['checkpoint'],versions[p]['checkpoint_sha256']) for p in parents]
    out=reconcile_checkpoints(target,pin,bases,receiver)
    result=append_verified(path,head,target,pin,out['checkpoint'],parents,out['reconciliation'])
    return {**result,'native_dispatches':out['native_dispatches'],'reused_queries':out['reused_queries'],'reconciliation':out['reconciliation']}


if __name__=='__main__':
    try:
        require(len(sys.argv)==4 and sys.argv[1]=='inspect','usage: historical_numeric_registry.py inspect PATH HEAD_SHA256')
        sys.stdout.buffer.write(canonical_archive(inspect(sys.argv[2],sys.argv[3])))
    except Exception as exc:
        print('DENIED:',type(exc).__name__,str(exc)[:200],file=sys.stderr);sys.exit(1)
