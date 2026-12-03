"""Explicit, archive-verified reclamation of a private inbox payload prefix.

Retain event-ID tombstones, task state, global sequence and delivery receipts.
Only a trusted installer may authorize this operation and pin a separately
retained archive anchor. No production graph or queue records are touched.
The compact tombstones and task index still grow; this is not full retention.
"""
import hashlib
import hmac
from .heavy_graph_archive import ZERO
from .heavy_graph_delivery import GraphDelivery,_canonical,_mac
from .heavy_graph_restore import GraphArchiveReader
from .heavy_task_queue import QueueUnavailable


def reclaim_archived_inbox_segment(delivery,reader,*,authorize):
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
    first=None
    for batches in reader.segments(after=after,previous=previous):
        check()
        if first is None:first=batches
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
        c.executemany('INSERT INTO inbox_retired_event VALUES(?)',[(e['event_id'],) for e in events])
        n=c.execute('DELETE FROM inbox_event WHERE seq>? AND seq<=?',(after,through)).rowcount
        if n!=len(events):raise QueueUnavailable('retention delete mismatch')
        c.execute('UPDATE inbox_retention SET through=?,archive_binding=?,archive_head=? WHERE id=1',(through,reader.binding,digest))
        check()
        return {'status':'reclaimed','through':through,'removed_payloads':n,'archive_segment_sha256':digest,'production_graph':False}
