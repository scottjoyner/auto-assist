import sqlite3
import pytest
from assistx.heavy_graph_history import GraphHistoryIndex
from assistx.heavy_task_queue import QueueUnavailable
from test_heavy_graph_archive import setup,open_archive
from test_heavy_graph_restore import reader
from test_heavy_task_queue import queue


def test_index_build_reopen_page_and_source_independence(queue):
    _,_,s,root=setup(queue);a=open_archive(s,root);a.tick();r=reader(a,s);ref=next(r.segments())[0]['payload']['events'][0]['task_ref'];s.path.rename(s.path.with_suffix('.offline'))
    path=queue.path.parent/'history.db';h=GraphHistoryIndex(path,reader=r,authorize=lambda *_:True)
    with pytest.raises(QueueUnavailable):h.task_page(ref)
    assert h.build()['cursor']==3
    h=GraphHistoryIndex(path,reader=r,authorize=lambda *_:True);assert h.build()['cursor']==3
    p=h.task_page(ref,limit=2);assert p['has_more'] and [x['event']['status'] for x in p['events']]==['queued','running']
    p=h.task_page(ref,after=p['next_after']);assert [x['event']['status'] for x in p['events']]==['completed'] and not p['has_more']
    with sqlite3.connect(path) as c:assert 'history_task_seq' in ' '.join(x[3] for x in c.execute('EXPLAIN QUERY PLAN SELECT * FROM history_event WHERE task_ref=? AND seq>? ORDER BY seq LIMIT ?', (ref,0,10)))


def test_index_tamper_and_segment_tamper_fail_closed(queue):
    _,_,s,root=setup(queue);a=open_archive(s,root);a.tick();r=reader(a,s);ref=next(r.segments())[0]['payload']['events'][0]['task_ref'];h=GraphHistoryIndex(queue.path.parent/'history.db',reader=r,authorize=lambda *_:True);h.build()
    with sqlite3.connect(h.path) as c:c.execute("UPDATE history_event SET event_id=? WHERE seq=1",('f'*64,))
    with pytest.raises(QueueUnavailable):h.task_page(ref)
    with pytest.raises(QueueUnavailable):h.build()
    p=next(root.glob('segment-*.json'));p.write_bytes(p.read_bytes()+b' ')
    with pytest.raises(QueueUnavailable):h.task_page(ref)


def test_history_authority_and_pinned_checkpoint(queue):
    i,d,s,root=setup(queue);a=open_archive(s,root);a.tick();r=reader(a,s);h=GraphHistoryIndex(queue.path.parent/'history.db',reader=r,authorize=lambda *_:True);h.build()
    queue.submit('a','new','query');i.tick(queue);d.tick(lambda b,_:s.accept(b));a.tick()
    with pytest.raises(QueueUnavailable):GraphHistoryIndex(h.path,reader=reader(a,s),authorize=lambda *_:True)
    h.authorize=lambda *_:False
    with pytest.raises(QueueUnavailable):h.task_page('a'*64)


def test_incremental_extension_only_reads_new_suffix(queue,monkeypatch):
    i,d,s,root=setup(queue);a=open_archive(s,root);a.tick();r=reader(a,s);h=GraphHistoryIndex(queue.path.parent/'history.db',reader=r,authorize=lambda *_:True);h.build()
    queue.submit('a','new','query');i.tick(queue);d.tick(lambda b,_:s.accept(b));a.tick();new=reader(a,s)
    seen=[];original=new._read
    def read(after):seen.append(after);return original(after)
    monkeypatch.setattr(new,'_read',read)
    result=h.extend(new);assert result['indexed_new_events']==1 and result['cursor']==4 and seen and set(seen)=={3}
    assert h.catch_up()['indexed_new_events']==0 and h.build()['cursor']==4
    with pytest.raises(ValueError):h.extend(r)


def test_time_range_pagination_and_equal_time_cursor(queue):
    _,_,s,root=setup(queue);a=open_archive(s,root);a.tick();r=reader(a,s);h=GraphHistoryIndex(queue.path.parent/'history.db',reader=r,authorize=lambda *_:True);h.build()
    events=[];after=None
    while True:
        p=h.time_page(start=0,end=10**10,after=after,limit=1);events.extend(p['events']);after=p['next_after']
        if not p['has_more']:break
    assert len(events)==3 and len({e['seq'] for e in events})==3 and [(e['event']['observed_at'],e['seq']) for e in events]==sorted((e['event']['observed_at'],e['seq']) for e in events)
    assert h.time_page(start=0,end=1)['events']==[]
    with sqlite3.connect(h.path) as c:assert 'history_time_seq' in ' '.join(x[3] for x in c.execute('EXPLAIN QUERY PLAN SELECT * FROM history_event WHERE observed_at>=? AND observed_at<? AND (observed_at,seq)>(?,?) ORDER BY observed_at,seq LIMIT ?', (0,10,0,0,10)))
    with pytest.raises(ValueError):h.time_page(start=float('nan'),end=1)
