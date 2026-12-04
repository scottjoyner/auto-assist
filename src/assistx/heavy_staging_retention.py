"""Reclaim only authenticated archived graph staging materialization.

The installer must independently pin the archive and authorize this exact
operation. Active task state, terminal task tombstones, cumulative cursors and
compact replay receipts remain;
no production graph is touched. SQLite free pages are reused, not compacted.
"""
import hashlib
import hmac
import json

from .heavy_graph_archive import ZERO
from .heavy_graph_delivery import _canonical, _mac
from .heavy_graph_inbox import _FINAL_STATUSES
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
        artifacts=0;events=0;retired_tasks=0
        for batch in first:
            p=batch['payload'];raw=_canonical(p)
            stored=c.execute('SELECT payload,through FROM staging_batch WHERE mac=?',(batch['mac'],)).fetchone()
            if stored is None or tuple(stored)!=(raw,p['through']):raise QueueUnavailable('staging archived batch mismatch')
            for e in p['events']:
                task='task:'+e['task_ref'];event='transition:'+e['event_id'];events+=1
                event_key=sink._node_key(event);task_key=sink._node_key(task);row=c.execute('SELECT kind,payload FROM staging_node WHERE id=?',(event_key,)).fetchone()
                if row is None or tuple(row)!=('transition',_canonical(e)) or c.execute("DELETE FROM staging_edge WHERE src=? AND dst=? AND relation='HAS_TRANSITION'",(task_key,event_key)).rowcount!=1:raise QueueUnavailable('staging archived transition mismatch')
                if 'artifact_ref' in e:
                    artifact='artifact:'+e['artifact_ref'];artifact_key=sink._node_key(artifact);row=c.execute('SELECT kind,payload FROM staging_node WHERE id=?',(artifact_key,)).fetchone()
                    if row is None or tuple(row)!=('artifact',_canonical({'worker_receipt_count':e['worker_receipt_count']})) or c.execute("DELETE FROM staging_edge WHERE src=? AND dst=? AND relation='HAS_ARTIFACT'",(event_key,artifact_key)).rowcount!=1:raise QueueUnavailable('staging archived artifact mismatch')
                    c.execute('INSERT INTO staging_retired_node VALUES(?)',(sink._retired_node_key(artifact),));c.execute('DELETE FROM staging_node WHERE id=?',(artifact_key,));artifacts+=1
                c.execute('INSERT INTO staging_retired_node VALUES(?)',(sink._retired_node_key(event),));c.execute('DELETE FROM staging_node WHERE id=?',(event_key,))
                if e['status'] in _FINAL_STATUSES:
                    task_row=c.execute("SELECT payload FROM staging_node WHERE id=? AND kind='task'",(task_key,)).fetchone()
                    if task_row is None or json.loads(task_row['payload']).get('status')!=e['status']:raise QueueUnavailable('terminal staging task state mismatch')
                    c.execute('INSERT INTO staging_retired_task VALUES(?)',(task_key,))
                    if c.execute('DELETE FROM staging_node WHERE id=?',(task_key,)).rowcount!=1:raise QueueUnavailable('terminal staging task reclamation mismatch')
                    retired_tasks+=1
            c.execute('INSERT INTO staging_retired_batch VALUES(?,?,?)',(bytes.fromhex(batch['mac']),p['through'],hashlib.sha256(raw.encode()).digest()));c.execute('DELETE FROM staging_batch WHERE mac=?',(batch['mac'],))
        for kind,n in [('transition',events),('artifact',artifacts),('task',retired_tasks),('edges',events+artifacts)]:
            if n:c.execute('UPDATE staging_counts SET n=n-? WHERE kind=?',(n,kind))
        c.execute('UPDATE staging_retention SET through=?,archive_binding=?,archive_head=? WHERE id=1',(through,reader.binding,digest));sink._counts(c)
        if verify_before_commit is not None and verify_before_commit() is not True:raise QueueUnavailable('retention evidence not confirmed')
        check()
        return {'status':'reclaimed','through':through,'removed_events':events,'removed_artifacts':artifacts,'retired_tasks':retired_tasks,'archive_segment_sha256':digest,'production_graph':False}


def audit_staging_retention(sink,reader,*,authorize,_connection=None):
    """Verify exact archive-to-tombstone identity after keyed-index compaction."""
    import os
    import sqlite3
    import stat
    if not isinstance(sink,ExecutionGraphStagingSink) or not isinstance(reader,GraphArchiveReader) or reader.source_binding!=sink.binding or not hmac.compare_digest(reader.source_key,sink.key):raise ValueError('archive and staging identity mismatch')
    def check():
        sink._check();reader._check();sink._parent()
        p=sink.path.lstat()
        if not stat.S_ISREG(p.st_mode) or p.st_uid!=os.geteuid() or p.st_mode&0o077 or p.st_nlink!=1 or authorize(sink.binding,str(sink.path),reader.binding,reader.cursor,reader.head) is not True:raise QueueUnavailable('staging retention audit custody or authority')
    check()
    owns_connection = _connection is None
    if owns_connection:
        c=sqlite3.connect(sink.path.as_uri()+'?mode=ro',uri=True,timeout=3,isolation_level=None);c.row_factory=sqlite3.Row
        c.execute('PRAGMA query_only=ON');c.execute('BEGIN')
    else:
        c=_connection
        if not c.in_transaction or c.execute('PRAGMA query_only').fetchone()[0]!=1:raise QueueUnavailable('staging retention audit requires a read-only stable snapshot')
    try:
        cp=sink._checkpoint(c);r=sink._retention(c);total=cp['event_count'];retired=r['through']
        if type(total) is not int or not 0<=retired<=total or retired>reader.cursor or reader.cursor>total or r['archive_binding'] not in (None,reader.binding):raise QueueUnavailable('staging retention archive coverage mismatch')
        sink._counts(c);expected_nodes=expected_batches=expected_retired_tasks=events=artifacts=0;cursor=0;previous=ZERO;boundary=retired==0
        for batches in reader.segments():
            check();payload=reader._payload(cursor,previous,batches);digest=hashlib.sha256(_canonical({'payload':payload,'mac':_mac(reader.key,'heavy-archive-segment.v1',payload)}).encode()).hexdigest()
            for batch in batches:
                p=batch['payload'];raw=_canonical(p);is_retired=p['through']<=retired
                if is_retired:
                    receipt=c.execute('SELECT through,digest FROM staging_retired_batch WHERE mac=?',(bytes.fromhex(batch['mac']),)).fetchone()
                    if receipt is None or tuple(receipt)!=(p['through'],hashlib.sha256(raw.encode()).digest()) or c.execute('SELECT 1 FROM staging_batch WHERE mac=?',(batch['mac'],)).fetchone():raise QueueUnavailable('staging retired batch identity mismatch')
                    expected_batches+=1
                else:
                    receipt=c.execute('SELECT payload,through FROM staging_batch WHERE mac=?',(batch['mac'],)).fetchone()
                    if receipt is None or tuple(receipt)!=(raw,p['through']) or c.execute('SELECT 1 FROM staging_retired_batch WHERE mac=?',(bytes.fromhex(batch['mac']),)).fetchone():raise QueueUnavailable('staging hot batch identity mismatch')
                for e in p['events']:
                    cursor+=1;event='transition:'+e['event_id'];event_key=sink._retired_node_key(event)
                    if cursor<=retired:
                        if c.execute('SELECT 1 FROM staging_retired_node WHERE node_key=?',(event_key,)).fetchone() is None or c.execute('SELECT 1 FROM staging_node WHERE id=?',(event_key,)).fetchone():raise QueueUnavailable('staging retired transition identity mismatch')
                        expected_nodes+=1
                        if e['status'] in _FINAL_STATUSES:
                            task_key=sink._node_key('task:'+e['task_ref'])
                            if c.execute('SELECT 1 FROM staging_retired_task WHERE task_key=?',(task_key,)).fetchone() is None or c.execute('SELECT 1 FROM staging_node WHERE id=?',(task_key,)).fetchone():raise QueueUnavailable('staging retired task identity mismatch')
                            expected_retired_tasks+=1
                    else:
                        row=c.execute('SELECT kind,payload FROM staging_node WHERE id=?',(event_key,)).fetchone()
                        if row is None or tuple(row)!=('transition',_canonical(e)) or c.execute('SELECT 1 FROM staging_retired_node WHERE node_key=?',(event_key,)).fetchone():raise QueueUnavailable('staging hot transition identity mismatch')
                        if e['status'] in _FINAL_STATUSES:
                            task_key=sink._node_key('task:'+e['task_ref']);task_row=c.execute('SELECT payload FROM staging_node WHERE id=?',(task_key,)).fetchone()
                            if task_row is None or json.loads(task_row['payload']).get('status')!=e['status']:raise QueueUnavailable('staging hot terminal task mismatch')
                    events+=1
                    if 'artifact_ref' in e:
                        artifact='artifact:'+e['artifact_ref'];artifact_key=sink._retired_node_key(artifact)
                        if cursor<=retired:
                            if c.execute('SELECT 1 FROM staging_retired_node WHERE node_key=?',(artifact_key,)).fetchone() is None or c.execute('SELECT 1 FROM staging_node WHERE id=?',(artifact_key,)).fetchone():raise QueueUnavailable('staging retired artifact identity mismatch')
                            expected_nodes+=1;artifacts+=1
                        else:
                            row=c.execute('SELECT kind,payload FROM staging_node WHERE id=?',(artifact_key,)).fetchone()
                            if row is None or tuple(row)!=('artifact',_canonical({'worker_receipt_count':e['worker_receipt_count']})) or c.execute('SELECT 1 FROM staging_retired_node WHERE node_key=?',(artifact_key,)).fetchone():raise QueueUnavailable('staging hot artifact identity mismatch')
                if cursor==retired:
                    if digest!=r['archive_head']:raise QueueUnavailable('staging retention boundary digest mismatch')
                    boundary=True
            previous=digest
        if cursor!=reader.cursor or not boundary:raise QueueUnavailable('staging retention archive boundary missing')
        if c.execute('SELECT count(*) FROM staging_retired_node').fetchone()[0]!=expected_nodes or c.execute('SELECT count(*) FROM staging_retired_batch').fetchone()[0]!=expected_batches or c.execute('SELECT count(*) FROM staging_retired_task').fetchone()[0]!=expected_retired_tasks:raise QueueUnavailable('staging replay index cardinality mismatch')
        check()
        if owns_connection:
            c.commit()
            live=sink.audit_counts()
            staging_counts=live['counts']
        else:
            staging_counts=sink._counts(c)
            expected={k:v for k,v in staging_counts.items() if v or k in ('edges','batches')}
            actual=dict(c.execute('SELECT kind,count(*) FROM staging_node GROUP BY kind').fetchall())
            actual.update(edges=c.execute('SELECT count(*) FROM staging_edge').fetchone()[0],batches=c.execute('SELECT count(*) FROM staging_batch').fetchone()[0]+c.execute('SELECT count(*) FROM staging_retired_batch').fetchone()[0])
            if expected!=actual or c.execute('PRAGMA foreign_key_check').fetchone() is not None:raise QueueUnavailable('staging audit mismatch')
        return {'status':'verified','retired_events':retired,'retired_nodes':expected_nodes,'retired_artifacts':artifacts,'retired_batches':expected_batches,'retired_tasks':expected_retired_tasks,'hot_events':total-retired,'total_events':total,'archive_cursor':reader.cursor,'archive_head_sha256':reader.head,'retention_cursor':retired,'retention_head_sha256':r['archive_head'] or '0'*64,'staging_counts':staging_counts,'production_graph':False}
    except BaseException:
        if owns_connection:c.rollback()
        raise
    finally:
        if owns_connection:c.close()