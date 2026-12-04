import sqlite3
import pytest
from assistx.heavy_graph_archive import GraphSegmentArchive
from assistx.heavy_task_queue import QueueUnavailable
from test_heavy_graph_staging_sink import sink
from test_heavy_graph_delivery import delivery
from test_heavy_graph_inbox import inbox,seed
from test_heavy_task_queue import queue,ALLOW


def setup(queue):
    seed(queue);i=inbox(queue);i.tick(queue);d=delivery(i);s=sink(queue,d)
    while d.pending(limit=1):d.tick(lambda b,_:s.accept(b),limit=1)
    root=queue.path.parent/'archive';root.mkdir(mode=0o700)
    return i,d,s,root


def open_archive(s,root):return GraphSegmentArchive(root,source=s,key=b'z'*32,authorize=ALLOW)


def test_segment_reopen_audit_and_source_preserved(queue):
    i,d,s,root=setup(queue);a=open_archive(s,root);r=a.tick();assert r['cursor']==3 and r['segments']==1
    queue.submit('a','next','query');i.tick(queue);d.tick(lambda b,_:s.accept(b))
    a=open_archive(s,root);assert a.tick()['cursor']==4;assert a.tick()['status']=='idle'
    assert a.audit()['segments']==2 and s.health()['events']==4 and len(list(root.glob('segment-*.json')))==2


def test_orphan_recovered_after_catalog_rollback_and_source_growth(queue):
    i,d,s,root=setup(queue);a=open_archive(s,root);original=a._seal
    def fail(*args):original(*args);raise RuntimeError('simulated crash before checkpoint')
    a._seal=fail
    with pytest.raises(RuntimeError):a.tick()
    queue.submit('a','next','query');i.tick(queue);d.tick(lambda b,_:s.accept(b))
    a=open_archive(s,root);r=a.tick();assert r['recovered_orphan'] and r['cursor']==3
    assert a.tick()['cursor']==4 and a.audit()['segments']==2


def test_tamper_or_missing_segment_fails_audit(queue):
    _,_,s,root=setup(queue);a=open_archive(s,root);a.tick();p=next(root.glob('segment-*.json'))
    p.write_bytes(p.read_bytes()+b' ')
    with pytest.raises(QueueUnavailable):a.audit()
    p.unlink()
    with pytest.raises(QueueUnavailable):a.audit()


def test_archive_wrong_key_and_revocation(queue):
    _,_,s,root=setup(queue);a=open_archive(s,root);a.tick()
    with pytest.raises(QueueUnavailable):GraphSegmentArchive(root,source=s,key=b'y'*32,authorize=ALLOW)
    a.authorize=lambda _:False
    with pytest.raises(QueueUnavailable):a.tick()


def test_archive_refuses_append_after_tail_corruption(queue):
    i,d,s,root=setup(queue);a=open_archive(s,root);a.tick();p=next(root.glob('segment-*.json'));p.write_bytes(p.read_bytes()+b' ')
    queue.submit('a','next','query');i.tick(queue);d.tick(lambda b,_:s.accept(b))
    with pytest.raises(QueueUnavailable):a.tick()
    assert len(list(root.glob('segment-*.json')))==1


def test_archive_segment_bound_and_exact_replay(queue):
    i,d,s,root=setup(queue)
    for n in range(20):
        t=queue.submit('a','next'+str(n),'query');queue.cancel('a',t['task_id'])
    i.tick(queue)
    while d.pending(limit=1):d.tick(lambda b,_:s.accept(b),limit=1)
    a=open_archive(s,root);assert a.tick()['cursor']==16;assert a.tick()['cursor']==32;assert a.tick()['cursor']==43
    assert a.tick()['status']=='idle' and a.audit()['segments']==3 and s.health()['events']==43


def test_reader_segments_with_evidence_matches_verified_chain(queue):
    from assistx.heavy_graph_restore import GraphArchiveReader

    i, d, s, root = setup(queue)
    archive = open_archive(s, root)
    assert archive.tick()["cursor"] == 3
    queue.submit("a", "next", "query")
    i.tick(queue)
    d.tick(lambda batch, _: s.accept(batch))
    assert archive.tick()["cursor"] == 4
    anchor = archive.audit()
    reader = GraphArchiveReader(
        root, source_binding=s.binding, source_key=s.key,
        key=b"z" * 32, authorize=ALLOW,
        expected_cursor=anchor["cursor"], expected_head=anchor["head"],
    )
    evidence = list(reader.segments_with_evidence())
    replay = list(reader.segments())
    assert [item[0] for item in evidence] == replay
    assert [(item[1], item[2]) for item in evidence] == [(0, 3), (3, 4)]
    assert evidence[-1][3] == anchor["head"]
    assert reader.audit()["cursor"] == anchor["cursor"]
