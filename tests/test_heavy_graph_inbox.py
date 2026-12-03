import copy
import sqlite3

import pytest
from test_heavy_task_queue import ALLOW, evidence, queue

from assistx.heavy_graph_inbox import ExecutionProjectionInbox
from assistx.heavy_graph_projection import export_transition_page
from assistx.heavy_task_queue import QueueUnavailable

KEY=b'x'*32

def inbox(queue,**kw):
    return ExecutionProjectionInbox(queue.path.parent/'inbox.db',source_id='source1',owner='a',key=KEY,authorize=ALLOW,**kw)

def seed(queue):
    a=queue.submit('a','1','private prompt');queue.submit('b','1','other prompt');c=queue.claim('w',authorize=ALLOW);r,artifact=evidence(a['task_id']);queue.finish('w',a['task_id'],c['claim_token'],r,authorize=ALLOW,artifact=artifact)

def page(queue,after=0,limit=2):return export_transition_page(queue,'a',after=after,limit=limit,authorize=ALLOW,key=KEY)

def test_commit_replay_restart_and_owner_isolation(queue):
    seed(queue);dest=inbox(queue);p=page(queue)
    assert dest.apply_page(0,p)['inserted']==2
    reopened=inbox(queue);assert reopened.apply_page(0,p)['status']=='replayed'
    assert reopened.tick(queue)['inserted']==1;assert reopened.tick(queue)['status']=='idle'
    with sqlite3.connect(dest.path) as c:
        assert c.execute('SELECT count(*) FROM inbox_event').fetchone()[0]==3
        assert c.execute('SELECT status FROM inbox_task').fetchone()[0]=='completed'
    for owner,source,key in [('b','source1',KEY),('a','source2',KEY),('a','source1',b'y'*32)]:
        with pytest.raises(QueueUnavailable):ExecutionProjectionInbox(dest.path,source_id=source,owner=owner,key=key,authorize=ALLOW)

def test_bad_page_rolls_back_event_and_cursor(queue):
    seed(queue);dest=inbox(queue);p=page(queue,limit=3);bad=copy.deepcopy(p);bad['events'][1]['task_ref']='b'*64
    with pytest.raises(QueueUnavailable):dest.apply_page(0,bad)
    assert dest.cursor()==0
    with sqlite3.connect(dest.path) as c:assert c.execute('SELECT count(*) FROM inbox_event').fetchone()[0]==0
    assert dest.apply_page(0,p)['inserted']==3
    bad=copy.deepcopy(p);bad['events'][0]['observed_at']+=1
    with pytest.raises(QueueUnavailable):dest.apply_page(0,bad)

def test_revocation_rolls_back(queue):
    seed(queue);dest=inbox(queue);p=page(queue);checks=iter([True,True,False]);dest.authorize=lambda _:next(checks)
    with pytest.raises(QueueUnavailable):dest.apply_page(0,p)
    dest.authorize=ALLOW;assert dest.cursor()==0


def test_legacy_retired_event_index_migrates_to_keyed_fixed_width(queue):
    dest=inbox(queue);event_id='a'*64
    task_ref='d'*64
    with sqlite3.connect(dest.path) as c:
        c.execute('DROP TABLE inbox_retired_event')
        c.execute('CREATE TABLE inbox_retired_event (event_id TEXT PRIMARY KEY) WITHOUT ROWID')
        c.execute('INSERT INTO inbox_retired_event VALUES(?)',(event_id,))
        c.execute('DROP TABLE inbox_task')
        c.execute('CREATE TABLE inbox_task (task_ref TEXT PRIMARY KEY,status TEXT NOT NULL) WITHOUT ROWID')
        c.execute('INSERT INTO inbox_task VALUES(?,?)',(task_ref,'completed'))
        c.execute('UPDATE inbox_checkpoint SET cursor=1,event_count=1 WHERE singleton=1')
        c.execute("UPDATE inbox_retention SET through=1,archive_binding=?,archive_head=? WHERE id=1",('b'*64,'c'*64))
    reopened=inbox(queue)
    with sqlite3.connect(reopened.path) as c:
        assert [r[1] for r in c.execute('PRAGMA table_info(inbox_retired_event)')]==['event_key']
        assert c.execute('SELECT event_key FROM inbox_retired_event').fetchone()[0]==reopened._retired_event_key(event_id)
        assert [r[1] for r in c.execute('PRAGMA table_info(inbox_task)')]==['task_key','status']
        assert c.execute('SELECT task_key,status FROM inbox_task').fetchone()==(reopened._task_key(task_ref),'completed')


def test_legacy_retired_event_index_migration_fails_closed_on_invalid_identity(queue):
    dest=inbox(queue)
    with sqlite3.connect(dest.path) as c:
        c.execute('DROP TABLE inbox_retired_event')
        c.execute('CREATE TABLE inbox_retired_event (event_id TEXT PRIMARY KEY) WITHOUT ROWID')
        c.execute("INSERT INTO inbox_retired_event VALUES('not-a-hex-event-id')")
    with pytest.raises(QueueUnavailable,match='legacy inbox replay index invalid'):inbox(queue)
    with sqlite3.connect(dest.path) as c:
        assert [r[1] for r in c.execute('PRAGMA table_info(inbox_retired_event)')]==['event_id']
        assert c.execute('SELECT event_id FROM inbox_retired_event').fetchone()[0]=='not-a-hex-event-id'


def test_legacy_task_index_migration_refuses_low_disk_headroom(queue,monkeypatch):
    from types import SimpleNamespace

    dest=inbox(queue)
    with sqlite3.connect(dest.path) as c:
        c.execute('DROP TABLE inbox_task')
        c.execute('CREATE TABLE inbox_task (task_ref TEXT PRIMARY KEY,status TEXT NOT NULL) WITHOUT ROWID')
        c.execute('INSERT INTO inbox_task VALUES(?,?)',('a'*64,'queued'))
    monkeypatch.setattr('assistx.heavy_graph_inbox.os.statvfs',lambda _:SimpleNamespace(f_bavail=1,f_frsize=4096))
    with pytest.raises(QueueUnavailable,match='migration disk headroom'):inbox(queue)
    with sqlite3.connect(dest.path) as c:
        assert [r[1] for r in c.execute('PRAGMA table_info(inbox_task)')]==['task_ref','status']
        assert c.execute('SELECT task_ref,status FROM inbox_task').fetchone()==('a'*64,'queued')
