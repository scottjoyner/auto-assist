import sqlite3
import pytest
from assistx.heavy_graph_restore import GraphArchiveReader,restore_archive
from assistx.heavy_graph_staging_sink import ExecutionGraphStagingSink
from assistx.heavy_task_queue import QueueUnavailable
from test_heavy_graph_archive import setup,open_archive
from test_heavy_task_queue import queue,ALLOW


def reader(a,s,**overrides):
    audit=a.audit();args=dict(source_binding=s.binding,source_key=s.key,key=b'z'*32,authorize=ALLOW,expected_cursor=audit['cursor'],expected_head=audit['head']);return GraphArchiveReader(a.root,**dict(args,**overrides))


def test_restore_without_original_source_and_resume(queue):
    i,d,s,root=setup(queue);a=open_archive(s,root);a.tick();r=reader(a,s)
    # Simulate original storage unavailable, without removing any file.
    s.path.rename(s.path.with_suffix('.offline'));dest=queue.path.parent/'restore.db'
    sink=ExecutionGraphStagingSink(dest,binding=s.binding,key=s.key,authorize=ALLOW)
    sink.accept(next(r.segments())[0]);assert sink.health()['cursor']==1
    result=restore_archive(r,dest,authorize=lambda *_:True)
    assert result['resumed_from']==1 and result['cursor']==3 and result['counts']=={'task':1,'transition':3,'artifact':1,'edges':4,'batches':3}
    assert restore_archive(r,dest,authorize=lambda *_:True)['resumed_from']==3


def test_corrupted_archive_refused_before_destination_created(queue):
    _,_,s,root=setup(queue);a=open_archive(s,root);a.tick();r=reader(a,s);p=next(root.glob('segment-*.json'));p.write_bytes(p.read_bytes()+b' ')
    dest=queue.path.parent/'restore.db'
    with pytest.raises(QueueUnavailable):restore_archive(r,dest,authorize=lambda *_:True)
    assert not dest.exists()


def test_pinned_prefix_and_wrong_anchor(queue):
    i,d,s,root=setup(queue);a=open_archive(s,root);a.tick();r=reader(a,s)
    queue.submit('a','new','query');i.tick(queue);d.tick(lambda b,_:s.accept(b));a.tick()
    assert restore_archive(r,queue.path.parent/'restore.db',authorize=lambda *_:True)['cursor']==3
    bad=reader(a,s,expected_head='a'*64)
    with pytest.raises(QueueUnavailable):bad.audit()


def test_restore_detects_same_count_content_corruption(queue):
    _,_,s,root=setup(queue);a=open_archive(s,root);a.tick();r=reader(a,s);dest=queue.path.parent/'restore.db'
    restore_archive(r,dest,authorize=lambda *_:True)
    with sqlite3.connect(dest) as c:c.execute("UPDATE staging_node SET payload='{}' WHERE kind='transition'")
    with pytest.raises(QueueUnavailable,match='transition mismatch'):restore_archive(r,dest,authorize=lambda *_:True)


def test_restore_denied_never_creates_destination(queue):
    _,_,s,root=setup(queue);a=open_archive(s,root);a.tick();r=reader(a,s);dest=queue.path.parent/'restore.db'
    with pytest.raises(QueueUnavailable):restore_archive(r,dest,authorize=lambda *_:False)
    assert not dest.exists()


def test_benchmark_restore_smoke_and_preflight_hold(tmp_path):
    import importlib.util
    from pathlib import Path
    script=Path(__file__).resolve().parents[1]/'scripts'/'benchmark-heavy-graph-staging.py'
    spec=importlib.util.spec_from_file_location('heavy_restore_bench_fixture',script);module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    denied=tmp_path/'denied'
    with pytest.raises(RuntimeError,match='host pressure HOLD'):module.run(denied,3,guard=lambda:False,restore=True)
    assert not denied.exists()
    result=module.run(tmp_path/'smoke',3,guard=lambda:True,restore=True)
    assert result['archive_restore']['cursor']==9 and result['archive_restore']['content_audit']=='verified'
    assert result['archive_restore']['source_unavailable_during_restore'] and result['archive_restore']['synthetic_keys_ephemeral']



def test_restore_accepts_million_event_bounded_capacity_without_raising_hot_limit(queue):
    _,_,s,root=setup(queue)
    a=open_archive(s,root)
    a.tick()
    r=reader(a,s)
    dest=queue.path.parent/'restore-large-capacity.db'
    result=restore_archive(
        r,dest,authorize=lambda *_:True,max_events=1_000_800,
    )
    assert result['cursor']==3
    assert result['counts']['transition']==3
    with pytest.raises(ValueError,match='capacity'):
        restore_archive(
            r,queue.path.parent/'restore-over-capacity.db',
            authorize=ALLOW,max_events=1_080_001,
        )
