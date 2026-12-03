"""Reclaim only authenticated archived graph staging materialization.

The installer must independently pin the archive and authorize this exact
operation. Task state, cumulative cursors and compact replay receipts remain;
no production graph is touched. SQLite free pages are reused, not compacted.
"""
import hashlib
import hmac

from .heavy_graph_archive import ZERO
from .heavy_graph_delivery import _canonical, _mac
from .heavy_graph_restore import GraphArchiveReader
from .heavy_graph_staging_sink import ExecutionGraphStagingSink
from .heavy_task_queue import QueueUnavailable


def reclaim_archived_staging_segment(sink,reader,*,authorize,verify_before_commit=None,verify_full_suffix=True):
    if not isinstance(sink,ExecutionGraphStagingSink) or not isinstance(reader,GraphArchiveReader) or reader.source_binding!=sink.binding or not hmac.compare_digest(reader.source_key,sink.key):raise ValueError('archive and staging identity mismatch')
    def check():
        sink._check();reader._check()
        if authorize(sink.binding,str(sink.path),reader.binding,reader.cursor,reader.head) is not True:raise QueueUnavailable('staging retention not authorized')
    check()
    with sink._db() as c:
        state=sink._retention(c);after=state['through'];previous=state['archive_head'] or ZERO
        if state['archive_binding'] not in (None,reader.binding) or after>reader.cursor:raise QueueUnavailable('staging archive rollback or mismatch')
    first=None;stream=reader.segments(after=after,previous=previous)
    try:
        for batches in stream:
            check()
            if first is None:
                first=batches
                if not verify_full_suffix:break
    finally:stream.close()
    if first is None:return {'status':'idle','through':after,'removed_events':0,'production_graph':False}
    payload=reader._payload(after,previous,first);through=payload['through'];digest=hashlib.sha256(_canonical({'payload':payload,'mac':_mac(reader.key,'heavy-archive-segment.v1',payload)}).encode()).hexdigest()
    with sink._db() as c:
        check();r=sink._retention(c);sink._counts(c)
        if tuple(r)!=tuple(state) or through>sink._checkpoint(c)['cursor']:raise QueueUnavailable('staging retention checkpoint changed')
        sealed=reader._read(after)
        if sealed is None or sealed[1]!=digest:raise QueueUnavailable('staging archive segment changed')
        artifacts=0;events=0
        for batch in first:
            p=batch['payload'];raw=_canonical(p)
            stored=c.execute('SELECT payload,through FROM staging_batch WHERE mac=?',(batch['mac'],)).fetchone()
            if stored is None or tuple(stored)!=(raw,p['through']):raise QueueUnavailable('staging archived batch mismatch')
            for e in p['events']:
                task='task:'+e['task_ref'];event='transition:'+e['event_id'];events+=1
                row=c.execute('SELECT kind,payload FROM staging_node WHERE id=?',(event,)).fetchone()
                if row is None or tuple(row)!=('transition',_canonical(e)) or c.execute("DELETE FROM staging_edge WHERE src=? AND dst=? AND relation='HAS_TRANSITION'",(task,event)).rowcount!=1:raise QueueUnavailable('staging archived transition mismatch')
                if 'artifact_ref' in e:
                    artifact='artifact:'+e['artifact_ref'];row=c.execute('SELECT kind,payload FROM staging_node WHERE id=?',(artifact,)).fetchone()
                    if row is None or tuple(row)!=('artifact',_canonical({'worker_receipt_count':e['worker_receipt_count']})) or c.execute("DELETE FROM staging_edge WHERE src=? AND dst=? AND relation='HAS_ARTIFACT'",(event,artifact)).rowcount!=1:raise QueueUnavailable('staging archived artifact mismatch')
                    c.execute('INSERT INTO staging_retired_node VALUES(?)',(artifact,));c.execute('DELETE FROM staging_node WHERE id=?',(artifact,));artifacts+=1
                c.execute('INSERT INTO staging_retired_node VALUES(?)',(event,));c.execute('DELETE FROM staging_node WHERE id=?',(event,))
            c.execute('INSERT INTO staging_retired_batch VALUES(?,?,?)',(batch['mac'],p['through'],hashlib.sha256(raw.encode()).hexdigest()));c.execute('DELETE FROM staging_batch WHERE mac=?',(batch['mac'],))
        for kind,n in [('transition',events),('artifact',artifacts),('edges',events+artifacts)]:
            if n:c.execute('UPDATE staging_counts SET n=n-? WHERE kind=?',(n,kind))
        c.execute('UPDATE staging_retention SET through=?,archive_binding=?,archive_head=? WHERE id=1',(through,reader.binding,digest));sink._counts(c)
        if verify_before_commit is not None and verify_before_commit() is not True:raise QueueUnavailable('retention evidence not confirmed')
        check()
        return {'status':'reclaimed','through':through,'removed_events':events,'removed_artifacts':artifacts,'archive_segment_sha256':digest,'production_graph':False}
