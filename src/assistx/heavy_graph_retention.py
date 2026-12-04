"""Explicit, archive-verified reclamation of a private inbox payload prefix.

Retain event-ID tombstones, active task state, terminal task tombstones, global sequence and delivery receipts.
Only a trusted installer may authorize this operation and pin a separately
retained archive anchor. No production graph or queue records are touched.
The compact tombstones and task index still grow; this is not full retention.
"""
import hashlib
import hmac
import json
import os
import sqlite3
import stat

from .heavy_graph_archive import ZERO
from .heavy_graph_delivery import GraphDelivery, _canonical, _mac
from .heavy_graph_inbox import _FINAL_STATUSES
from .heavy_graph_restore import GraphArchiveReader
from .heavy_task_queue import QueueUnavailable


def reclaim_archived_inbox_segment(delivery,reader,*,authorize,verify_before_commit=None,verify_full_suffix=True):
    if not isinstance(delivery,GraphDelivery) or not isinstance(reader,GraphArchiveReader) or reader.source_binding!=delivery.binding or not hmac.compare_digest(reader.source_key,delivery.key):raise ValueError('archive and delivery identity mismatch')
    inbox=delivery.inbox
    def check():
        inbox._check();delivery._check();reader._check()
        if authorize(inbox.owner,str(inbox.path),reader.binding,reader.cursor,reader.head) is not True:raise QueueUnavailable('retention not authorized')
    check()
    with inbox._db() as c:
        state=inbox._retention(c);after=state['through'];previous=state['archive_head'] or ZERO
        if state['archive_binding'] not in (None,reader.binding) or after>reader.cursor:raise QueueUnavailable('retention archive rollback or mismatch')
    # Authenticate the complete suffix against the independently pinned head
    # before modifying the inbox. Retain only the first bounded segment.
    first=None;stream=reader.segments(after=after,previous=previous)
    try:
        for batches in stream:
            check()
            if first is None:
                first=batches
                if not verify_full_suffix:break
    finally:stream.close()
    if first is None:return {'status':'idle','through':after,'removed_payloads':0,'production_graph':False}
    payload=reader._payload(after,previous,first);through=payload['through']
    digest=hashlib.sha256(_canonical({'payload':payload,'mac':_mac(reader.key,'heavy-archive-segment.v1',payload)}).encode()).hexdigest()
    events=[e for batch in first for e in batch['payload']['events']]
    with inbox._db() as c:
        check();r=inbox._retention(c)
        if (r['through'],r['archive_binding'],r['archive_head'])!=(state['through'],state['archive_binding'],state['archive_head']):raise QueueUnavailable('retention checkpoint changed')
        delivery._state(c)
        destinations=c.execute('SELECT destination,cursor,pending FROM inbox_delivery').fetchall()
        if not destinations or any(type(d['cursor']) is not int or not through<=d['cursor']<=inbox._checkpoint(c)['event_count'] for d in destinations):raise QueueUnavailable('unacknowledged destination prefix')
        rows=c.execute('SELECT seq,event_id,task_ref,payload FROM inbox_event WHERE seq>? AND seq<=? ORDER BY seq',(after,through)).fetchall()
        if len(rows)!=len(events) or any((row['seq'],row['event_id'],row['task_ref'],row['payload'])!=(seq,e['event_id'],e['task_ref'],inbox._event(e)) for seq,(row,e) in enumerate(zip(rows,events),after+1)):raise QueueUnavailable('archive does not match retained inbox payloads')
        # Recheck the exact sealed segment at the point of reclamation. Archive
        # durability and independent replication remain installer obligations.
        sealed=reader._read(after)
        if sealed is None or sealed[1]!=digest:raise QueueUnavailable('retention segment changed')
        c.executemany('INSERT INTO inbox_retired_event VALUES(?)',[(inbox._retired_event_key(e['event_id']),) for e in events])
        retired_tasks=0
        for event in events:
            if event['status'] in _FINAL_STATUSES:
                task_key=inbox._task_key(event['task_ref']);state_row=c.execute('SELECT status FROM inbox_task WHERE task_key=?',(task_key,)).fetchone()
                if state_row is None or state_row['status']!=event['status']:raise QueueUnavailable('terminal task state mismatch during retention')
                c.execute('INSERT INTO inbox_retired_task VALUES(?)',(task_key,))
                if c.execute('DELETE FROM inbox_task WHERE task_key=?',(task_key,)).rowcount!=1:raise QueueUnavailable('terminal task state reclamation mismatch')
                retired_tasks+=1
        n=c.execute('DELETE FROM inbox_event WHERE seq>? AND seq<=?',(after,through)).rowcount
        if n!=len(events):raise QueueUnavailable('retention delete mismatch')
        c.execute('UPDATE inbox_retention SET through=?,archive_binding=?,archive_head=? WHERE id=1',(through,reader.binding,digest))
        if verify_before_commit is not None and verify_before_commit() is not True:raise QueueUnavailable('retention evidence not confirmed')
        check()
        return {'status':'reclaimed','through':through,'removed_payloads':n,'retired_tasks':retired_tasks,'archive_segment_sha256':digest,'production_graph':False}

def audit_inbox_retention(delivery,reader,*,authorize,_connection=None):
    """Audit retained payload continuity and exact archived replay tombstones.

    A read-only snapshot avoids reserving the SQLite writer lock. This is an
    explicit streaming audit, not an O(1) health probe or a deletion grant.
    Free pages are reusable by SQLite; no VACUUM or filesystem shrink occurs.
    """
    if not isinstance(delivery,GraphDelivery) or not isinstance(reader,GraphArchiveReader) or reader.source_binding!=delivery.binding or not hmac.compare_digest(reader.source_key,delivery.key):raise ValueError('archive and delivery identity mismatch')
    inbox=delivery.inbox
    def check():
        inbox._check();delivery._check();reader._check();inbox._parent()
        p=inbox.path.lstat()
        if not stat.S_ISREG(p.st_mode) or p.st_uid!=os.geteuid() or p.st_mode&0o077 or p.st_nlink!=1 or authorize(inbox.owner,str(inbox.path),reader.binding,reader.cursor,reader.head) is not True:raise QueueUnavailable('retention audit custody or authority')
    check()
    owns_connection = _connection is None
    if owns_connection:
        c=sqlite3.connect(inbox.path.as_uri()+'?mode=ro',uri=True,timeout=3,isolation_level=None);c.row_factory=sqlite3.Row
        c.execute('PRAGMA query_only=ON');c.execute('BEGIN')
    else:
        c=_connection
        if not c.in_transaction or c.execute('PRAGMA query_only').fetchone()[0]!=1:raise QueueUnavailable('retention audit requires a read-only stable snapshot')
    try:
        cp=inbox._checkpoint(c);r=inbox._retention(c);total=cp['event_count'];retired=r['through']
        if type(total) is not int or not 0<=retired<=total or retired>reader.cursor or reader.cursor>total or r['archive_binding'] not in (None,reader.binding):raise QueueUnavailable('retention archive coverage mismatch')
        delivery._state(c)
        if c.execute('SELECT 1 FROM inbox_delivery WHERE cursor<? OR cursor>? LIMIT 1',(retired,total)).fetchone():raise QueueUnavailable('retention destination cursor mismatch')
        if c.execute('SELECT count(*) FROM inbox_retired_event').fetchone()[0]!=retired:raise QueueUnavailable('retention tombstone count mismatch')
        for row in c.execute('SELECT event_id FROM inbox_event'):
            if c.execute('SELECT 1 FROM inbox_retired_event WHERE event_key=?',(inbox._retired_event_key(row['event_id']),)).fetchone():raise QueueUnavailable('retention duplicate live event')
        cursor=0;previous=ZERO;boundary=retired==0;expected_retired_tasks=0
        for batches in reader.segments():
            check()
            payload=reader._payload(cursor,previous,batches)
            digest=hashlib.sha256(_canonical({'payload':payload,'mac':_mac(reader.key,'heavy-archive-segment.v1',payload)}).encode()).hexdigest()
            for batch in batches:
                for event in batch['payload']['events']:
                    cursor+=1
                    if cursor<=retired:
                        if c.execute('SELECT 1 FROM inbox_retired_event WHERE event_key=?',(inbox._retired_event_key(event['event_id']),)).fetchone() is None:raise QueueUnavailable('retention tombstone identity mismatch')
                        if event['status'] in _FINAL_STATUSES:
                            task_key=inbox._task_key(event['task_ref'])
                            if c.execute('SELECT 1 FROM inbox_retired_task WHERE task_key=?',(task_key,)).fetchone() is None or c.execute('SELECT 1 FROM inbox_task WHERE task_key=?',(task_key,)).fetchone():raise QueueUnavailable('retention terminal task identity mismatch')
                            expected_retired_tasks+=1
                    else:
                        row=c.execute('SELECT event_id,task_ref,payload FROM inbox_event WHERE seq=?',(cursor,)).fetchone()
                        if row is None or tuple(row)!=(event['event_id'],event['task_ref'],inbox._event(event)):raise QueueUnavailable('retention archived hot evidence mismatch')
                        if event['status'] in _FINAL_STATUSES:
                            task_state=c.execute('SELECT status FROM inbox_task WHERE task_key=?',(inbox._task_key(event['task_ref']),)).fetchone()
                            if task_state is None or task_state['status']!=event['status']:raise QueueUnavailable('retention hot terminal task state mismatch')
            if cursor==retired:
                if digest!=r['archive_head']:raise QueueUnavailable('retention boundary digest mismatch')
                boundary=True
            previous=digest
        if not boundary:raise QueueUnavailable('retention boundary missing')
        if c.execute('SELECT count(*) FROM inbox_retired_task').fetchone()[0]!=expected_retired_tasks:raise QueueUnavailable('retention terminal task index cardinality mismatch')
        seq=retired
        for row in c.execute('SELECT seq,event_id,task_ref,payload FROM inbox_event ORDER BY seq'):
            seq+=1
            try:e=json.loads(row['payload'])
            except (TypeError,ValueError,RecursionError) as exc:raise QueueUnavailable('invalid hot evidence') from exc
            if row['seq']!=seq or inbox._event(e)!=row['payload'] or (e['event_id'],e['task_ref'])!=(row['event_id'],row['task_ref']):raise QueueUnavailable('retention hot sequence or payload mismatch')
            if seq%100==0:check()
        if seq!=total:raise QueueUnavailable('retention hot sequence incomplete')
        page_bytes=c.execute('PRAGMA page_size').fetchone()[0];free_pages=c.execute('PRAGMA freelist_count').fetchone()[0]
        check()
        report={'status':'verified','retired_payloads':retired,'retired_tasks':expected_retired_tasks,'hot_payloads':total-retired,'total_events':total,'hot_capacity_remaining':max(0,inbox.max_events-(total-retired)),'archive_cursor':reader.cursor,'archive_head_sha256':reader.head,'retention_cursor':retired,'retention_head_sha256':r['archive_head'] or '0'*64,'sqlite_reusable_page_bytes':page_bytes*free_pages,'production_graph':False,'filesystem_compacted':False}
        if owns_connection:c.commit()
        return report
    except BaseException:
        if owns_connection:c.rollback()
        raise
    finally:
        if owns_connection:c.close()