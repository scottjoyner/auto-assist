"""Source-independent, bounded-memory restoration of an authenticated archive.

The caller pins a separately retained, trusted archive checkpoint. Restore
only targets an isolated staging database; no production writes or pruning.
Replaying from the beginning is deliberate: every already-committed batch is
checked for exact equality, including when resuming a partially restored file.
"""
import hmac
import os
import re
import sqlite3
import stat
from contextlib import contextmanager
from pathlib import Path

from .heavy_graph_archive import MAX_BATCHES, ZERO, GraphSegmentArchive
from .heavy_graph_delivery import _canonical, _mac, _open
from .heavy_graph_inbox import ExecutionProjectionInbox
from .heavy_graph_staging_sink import ExecutionGraphStagingSink
from .heavy_task_queue import QueueUnavailable

_HEX=re.compile(r'[0-9a-f]{64}\Z')

class GraphArchiveReader:
    # Same bounded file format and integrity checks as the archive writer.
    _file=GraphSegmentArchive._file
    _read=GraphSegmentArchive._read
    _payload=GraphSegmentArchive._payload

    def __init__(self,root,*,source_binding,source_key,key,authorize,expected_cursor,expected_head):
        self.root=Path(root);self.path=self.root/'catalog.db';self.source_binding=source_binding;self.source_key=source_key;self.key=key;self.authorize=authorize
        if not self.root.is_absolute() or not isinstance(source_binding,str) or not _HEX.fullmatch(source_binding) or not isinstance(key,bytes) or len(key)<32 or not isinstance(source_key,bytes) or len(source_key)<32 or hmac.compare_digest(key,source_key) or type(expected_cursor) is not int or not 0<=expected_cursor<=2**63-1 or not isinstance(expected_head,str) or not _HEX.fullmatch(expected_head) or (expected_cursor==0)!=(expected_head==ZERO):raise ValueError('invalid archive restore policy')
        self.binding=_mac(key,'heavy-archive-binding.v1',{'source':source_binding});self.cursor=expected_cursor;self.head=expected_head
        self._check()
    def _check(self):
        try:p=self.root.lstat();f=self.path.lstat()
        except OSError as exc:raise QueueUnavailable('archive reader custody') from exc
        if not stat.S_ISDIR(p.st_mode) or p.st_uid!=os.geteuid() or p.st_mode&0o077 or not stat.S_ISREG(f.st_mode) or f.st_uid!=os.geteuid() or f.st_mode&0o077 or f.st_nlink!=1 or self.authorize(self.source_binding) is not True:raise QueueUnavailable('archive reader custody or authority')
    @contextmanager
    def _snapshot(self):
        self._check();c=sqlite3.connect(self.path.as_uri()+'?mode=ro',uri=True,timeout=3,isolation_level=None);c.row_factory=sqlite3.Row
        try:
            c.execute('PRAGMA query_only=ON');c.execute('BEGIN')
            r=c.execute('SELECT * FROM archive_checkpoint WHERE id=1').fetchone()
            if r is None or r['binding']!=self.binding or type(r['cursor']) is not int or r['cursor']<self.cursor:raise QueueUnavailable('archive checkpoint behind trusted anchor')
            if self.cursor:
                anchor=c.execute('SELECT digest FROM archive_segment WHERE through=?',(self.cursor,)).fetchone()
                if anchor is None or anchor['digest']!=self.head:raise QueueUnavailable('archive anchor mismatch')
            if r['cursor']==self.cursor and r['head']!=self.head:raise QueueUnavailable('archive head mismatch')
            yield c;self._check();c.commit()
        except BaseException:c.rollback();raise
        finally:c.close()
    def segments_with_evidence(self,*,after=0,previous=ZERO):
        """Stream verified segments with their authenticated sealed boundaries."""
        if type(after) is not int or not 0<=after<=self.cursor or not isinstance(previous,str) or not _HEX.fullmatch(previous) or (after==0)!=(previous==ZERO):raise ValueError('invalid archive boundary')
        with self._snapshot() as c:
            if after:
                anchor=c.execute('SELECT digest FROM archive_segment WHERE through=?',(after,)).fetchone()
                if anchor is None or anchor['digest']!=previous:raise QueueUnavailable('archive suffix boundary mismatch')
            cursor=after
            for row in c.execute('SELECT * FROM archive_segment WHERE start_after>=? AND start_after<? ORDER BY start_after',(after,self.cursor)):
                self._check();sealed=self._read(cursor)
                if sealed is None:raise QueueUnavailable('archive segment missing')
                envelope,digest=sealed;p=envelope['payload'];batches=p.get('batches');start=cursor
                if not isinstance(batches,list) or not 1<=len(batches)<=MAX_BATCHES:raise QueueUnavailable('invalid archive segment')
                for b in batches:
                    q=_open(self.source_key,'heavy-graph-batch.v1',b)
                    if set(q)!={'binding','after','through','events'} or q['binding']!=self.source_binding or type(q['after']) is not int or q['after']!=cursor or type(q['through']) is not int or not isinstance(q['events'],list) or not 1<=len(q['events'])<=100 or q['through']!=cursor+len(q['events']):raise QueueUnavailable('invalid archived batch')
                    for event in q['events']:ExecutionProjectionInbox._event(event)
                    if len({e['event_id'] for e in q['events']})!=len(q['events']):raise QueueUnavailable('duplicate archived event')
                    cursor=q['through']
                if cursor>self.cursor or p!=self._payload(start,previous,batches) or (row['start_after'],row['through'],row['previous'],row['digest'])!=(start,cursor,previous,digest):raise QueueUnavailable('archive segment chain mismatch')
                previous=digest;self._check();yield batches,start,cursor,digest
            if (cursor,previous)!=(self.cursor,self.head):raise QueueUnavailable('archive trusted prefix incomplete')

    def segments(self,*,after=0,previous=ZERO):
        """Stream a pinned prefix or suffix from an independently trusted boundary."""
        for batches,_,_,_ in self.segments_with_evidence(after=after,previous=previous):
            yield batches

    def audit(self):
        n=0;count=0
        for batches in self.segments():n+=1;count+=len(batches)
        return {'status':'verified','cursor':self.cursor,'head':self.head,'segments':n,'batches':count}


def restore_archive(reader,destination,*,authorize,max_events=1_080_000):
    """Verify pinned archive then rebuild/replay a dedicated staging file.

    Two streaming passes avoid dispatching any restore effects before the full
    trusted prefix has been authenticated. Interrupted restores remain isolated
    and can be resumed by passing the same destination and anchor. No deletion.
    """
    if not isinstance(reader,GraphArchiveReader):raise ValueError('invalid archive reader')
    dest=Path(destination)
    if not dest.is_absolute() or dest.parent.resolve()==reader.root.resolve() or type(max_events) is not int or not 100<=max_events<=1_080_000 or reader.cursor>max_events:raise ValueError('invalid isolated restore destination or capacity')
    def check():
        reader._check()
        if authorize(reader.source_binding,str(dest)) is not True:raise QueueUnavailable('restore destination not authorized')
    check();verified=reader.audit();check()
    sink=ExecutionGraphStagingSink(dest,binding=reader.source_binding,key=reader.source_key,authorize=lambda binding:binding==reader.source_binding and authorize(binding,str(dest)) is True,max_events=max_events)
    initial=sink.health()['cursor']
    if initial>reader.cursor:raise QueueUnavailable('restore destination ahead of anchor')
    for batches in reader.segments():
        for batch in batches:
            check();sink.accept(batch)
    check();health=sink.health();audit=sink.audit_counts()
    if health['cursor']!=reader.cursor or health['events']!=reader.cursor or health['batches']!=verified['batches']:raise QueueUnavailable('restored graph checkpoint mismatch')
    # Count audits alone do not establish exact graph content. Compare the
    # deterministic event and artifact materialization to every sealed event;
    # verify final task state using the latest transition for each task.
    with sink._db() as c:
        c.execute('PRAGMA temp_store=FILE')
        c.execute('CREATE TEMP TABLE restore_latest(task BLOB PRIMARY KEY,status TEXT NOT NULL) WITHOUT ROWID')
        artifacts=0
        for batches in reader.segments():
            for b in batches:
                for e in b['payload']['events']:
                    task='task:'+e['task_ref'];event='transition:'+e['event_id'];task_key=sink._node_key(task);event_key=sink._node_key(event)
                    c.execute('INSERT INTO restore_latest VALUES(?,?) ON CONFLICT(task) DO UPDATE SET status=excluded.status',(task_key,e['status']))
                    row=c.execute('SELECT kind,payload FROM staging_node WHERE id=?',(event_key,)).fetchone()
                    if row is None or row['kind']!='transition' or row['payload']!=_canonical(e) or c.execute('SELECT 1 FROM staging_edge WHERE src=? AND dst=? AND relation=?',(task_key,event_key,'HAS_TRANSITION')).fetchone() is None:raise QueueUnavailable('restored transition mismatch')
                    if 'artifact_ref' in e:
                        artifacts+=1
                        artifact='artifact:'+e['artifact_ref'];artifact_key=sink._node_key(artifact);row=c.execute('SELECT kind,payload FROM staging_node WHERE id=?',(artifact_key,)).fetchone()
                        if row is None or row['kind']!='artifact' or row['payload']!=_canonical({'worker_receipt_count':e['worker_receipt_count']}) or c.execute('SELECT 1 FROM staging_edge WHERE src=? AND dst=? AND relation=?',(event_key,artifact_key,'HAS_ARTIFACT')).fetchone() is None:raise QueueUnavailable('restored artifact mismatch')
        if artifacts!=health['nodes'].get('artifact',0) or health['edges']!=reader.cursor+artifacts:raise QueueUnavailable('restored artifact cardinality mismatch')
        # The disk-backed temporary index preserves latest task state without
        # keeping the entire task history in a Python set.
        if c.execute("SELECT count(*) FROM restore_latest").fetchone()[0]!=health['nodes'].get('task',0) or c.execute("SELECT 1 FROM restore_latest t LEFT JOIN staging_node n ON n.id=t.task WHERE n.id IS NULL OR n.kind<>'task' OR n.payload<>json_object('status',t.status) LIMIT 1").fetchone() is not None:raise QueueUnavailable('restored task state mismatch')
    check()
    return {'status':'verified','cursor':reader.cursor,'head':reader.head,'resumed_from':initial,'segments':verified['segments'],'counts':audit['counts'],'production_graph':False,'source_pruned':False}
