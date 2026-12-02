import json,sqlite3
import pytest
from assistx.heavy_graph_context import GraphContext
from assistx.heavy_graph_projection import export_transition_page
from assistx.heavy_task_queue import QueueUnavailable
from assistx.lfm3_agent_canary import ToolUnavailable
from test_heavy_task_queue import queue,ALLOW,evidence

def node(trace):
    return {'node_id':'node-1','trace_id':trace,'span_id':'span','trace_name':'record','trace_kind':'trace','source_type':'agent','timestamp_utc_unverified':'recorded','status':'ok','node_type':'span','message_untrusted':True,'feature_or_embedding_returned':False,'message':'private text','extra':'private secret'}

def page(trace):return {'read_only':True,'scanned_scope':'trace_id=<pinned>','truncated':False,'results':[node(trace)]}

def test_graph_evidence_is_fixed_read_only_owner_scope():
    calls=[]
    def read(args,seconds):calls.append(args);assert 0<seconds<=5;return page(args['value'])
    g=GraphContext(read_slice=read,select_traces=lambda owner,q:['trace-1'],authorize_owner=lambda o:o=='a',authorize_trace=lambda o,t:o=='a' and t=='trace-1')
    _,tools=g('a','arbitrary prompt');tool=tools['sensorgraph_evidence'];assert tool.required
    r=tool.call();assert calls==[{'key':'trace_id','value':'trace-1','limit':8,'cursor':''}]
    assert r['recorded_not_live'] and len(r['evidence_sha256'])==64 and 'private' not in json.dumps(r)
    with pytest.raises(ToolUnavailable):g('b','query')[1]['sensorgraph_evidence'].call()
    assert len(calls)==1

@pytest.mark.parametrize('mutate',[lambda p:p.update(read_only=False),lambda p:p['results'][0].update(trace_id='other'),lambda p:p['results'][0].update(feature_or_embedding_returned=True),lambda p:p.update(scanned_scope='all')])
def test_graph_rejects_untrusted_slice(mutate):
    def read(*_):p=page('trace-1');mutate(p);return p
    g=GraphContext(read_slice=read,select_traces=lambda *_:['trace-1'],authorize_owner=ALLOW,authorize_trace=lambda *_:True)
    with pytest.raises(ToolUnavailable):g('a','query')[1]['sensorgraph_evidence'].call()

def test_projection_is_replay_safe_owner_scoped_and_metadata_only(queue):
    a=queue.submit('a','one','private query');b=queue.submit('b','one','other query');c=queue.claim('w',authorize=ALLOW)
    assert c['task_id']==a['task_id'];result,artifact=evidence(a['task_id'],'private answer')
    queue.finish('w',a['task_id'],c['claim_token'],result,authorize=ALLOW,artifact=artifact)
    def read(after=0,limit=2):return export_transition_page(queue,'a',after=after,limit=limit,authorize=lambda o:o=='a',key=b'x'*32)
    first=read();assert first==read() and first['has_more'];second=read(first['next_after']);assert not second['has_more']
    events=first['events']+second['events'];assert [e['status'] for e in events]==['queued','running','completed'];assert len({e['task_ref'] for e in events})==1 and len({e['event_id'] for e in events})==3
    assert events[-1]['worker_receipt_count']==2 and 'artifact_ref' in events[-1]
    raw=json.dumps(events);assert all(x not in raw for x in ('private query','private answer','receipt-1',a['task_id'],b['task_id'],c['claim_token'],result['artifact_ref']))
    with pytest.raises(QueueUnavailable):export_transition_page(queue,'b',after=0,limit=2,authorize=lambda o:o=='a',key=b'x'*32)
    with sqlite3.connect(queue.path) as db:db.execute("UPDATE heavy_artifact SET payload='{}'")
    with pytest.raises(QueueUnavailable):read(first['next_after'])


def test_ranked_graph_context_prefers_relevant_metadata_and_reports_omissions():
    def read(args,seconds):
        t=args['value'];p=page(t)
        p['truncated']=True
        p['results']=[dict(node(t),node_id='a',trace_name='miscellaneous'),dict(node(t),node_id='b',trace_name='Ornith R9700'),dict(node(t),node_id='c',trace_name='Ornith context')]
        return p
    g=GraphContext(read_slice=read,select_traces=lambda *_:['trace-1'],authorize_owner=ALLOW,authorize_trace=lambda *_:True,record_limit=1)
    r=g('a','Ornith R9700 context')[1]['sensorgraph_evidence'].call()
    assert [x['node_id'] for x in r['pages'][0]['records']]==['b']
    assert r['coverage']['candidate_count']==3 and r['coverage']['included_count']==1 and r['coverage']['omitted_count']==2
    assert r['coverage']['upstream_truncated'] and len(r['coverage']['candidate_sha256'])==64
    assert r==g('a','Ornith R9700 context')[1]['sensorgraph_evidence'].call()


def test_graph_ranking_rejects_cross_trace_node_identity_conflict():
    g=GraphContext(read_slice=lambda args,_:page(args['value']),select_traces=lambda *_:['trace-1','trace-2'],authorize_owner=ALLOW,authorize_trace=lambda *_:True)
    with pytest.raises(ToolUnavailable):g('a','query')[1]['sensorgraph_evidence'].call()


def test_graph_ranking_preserves_complete_records_under_byte_cap():
    def read(args,_):
        t=args['value'];p=page(t);p['results']=[dict(node(t),node_id=str(i),trace_name='x'*120) for i in range(8)];return p
    g=GraphContext(read_slice=read,select_traces=lambda *_:['trace-1'],authorize_owner=ALLOW,authorize_trace=lambda *_:True,evidence_bytes=1800)
    r=g('a','query')[1]['sensorgraph_evidence'].call()
    assert 0<r['coverage']['included_count']<8
    assert all(len(x['trace_name'])==120 for x in r['pages'][0]['records'])
    assert len(json.dumps(r,ensure_ascii=False,separators=(',',':')).encode())<=1800

@pytest.mark.parametrize('case',['empty_selection','empty_page','truncated','omitted','full'])
def test_required_graph_coverage_drives_durable_outcome(queue,case):
    from assistx.heavy_queued_executor import QueuedHeavyExecutor
    from assistx.heavy_task_worker import run_one
    from assistx.lfm3_admitted_runner import BrokerResult
    from test_heavy_queued_executor import T
    def read(args,_):
        p=page(args['value'])
        if case=='empty_page':p['results']=[]
        if case=='truncated':p['truncated']=True
        if case=='omitted':p['results'].append(dict(node(args['value']),node_id='other'))
        return p
    g=GraphContext(read_slice=read,select_traces=lambda *_:[] if case=='empty_selection' else ['trace-1'],authorize_owner=ALLOW,authorize_trace=lambda *_:True,record_limit=1)
    task=queue.submit('a','graph','inspect trace')
    def complete(target,body,seconds):
        obs=json.loads(body['messages'][1]['content'])['observations'][0]
        assert obs['status']==('ok' if case=='full' else 'partial')
        assert obs['data']['coverage']['complete_selected_scope'] is (case=='full')
        return BrokerResult(target,'{"action":"final","answer":"candidate"}','stop','receipt',True)
    ex=QueuedHeavyExecutor(pin=T.pin,resolve=lambda _:T,complete=complete,tokenize=lambda _:100,context_provider=g,authorize_owner=ALLOW)
    result=run_one(queue,'worker',authorize_worker=ALLOW,authorize_owner=ALLOW,ready=lambda:True,execute=ex)
    artifact=queue.artifact('a',task['task_id'])['artifact']
    assert result['status']==('completed' if case=='full' else 'partial')
    assert artifact['receipts']==['receipt'] and artifact['reason']==(None if case=='full' else 'evidence_incomplete')
    assert 'coverage' in artifact['observations'][0]['data']


def test_unicode_graph_evidence_meets_actual_wire_budget():
    def read(args,_):
        t=args['value'];p=page(t);p['results']=[dict(node(t),node_id=str(i),trace_name='界'*120) for i in range(8)];return p
    g=GraphContext(read_slice=read,select_traces=lambda *_:['trace-1'],authorize_owner=ALLOW,authorize_trace=lambda *_:True,evidence_bytes=2500)
    r=g('a','query')[1]['sensorgraph_evidence'].call()
    assert len(json.dumps(r,allow_nan=False).encode())<=2500
    assert 0<r['coverage']['included_count']<8 and not r['coverage']['complete_selected_scope']


def test_graph_revocation_during_ranking_never_returns_evidence(monkeypatch):
    import assistx.heavy_graph_context as module
    allowed=[True];rank=module._rank_pages
    def revoke(*a):
        r=rank(*a);allowed[0]=False;return r
    monkeypatch.setattr(module,'_rank_pages',revoke)
    g=GraphContext(read_slice=lambda args,_:page(args['value']),select_traces=lambda *_:['trace-1'],authorize_owner=ALLOW,authorize_trace=lambda *_:allowed[0])
    with pytest.raises(ToolUnavailable):g('a','query')[1]['sensorgraph_evidence'].call()


def test_owner_index_migrates_existing_history_and_uses_read_only_snapshot(queue):
    from assistx.heavy_task_queue import HeavyTaskQueue
    from assistx.heavy_graph_projection import _PAGE_SQL
    a=queue.submit('a','one','query');queue.submit('b','two','query')
    before=export_transition_page(queue,'a',after=0,limit=100,authorize=ALLOW,key=b'x'*32)
    with sqlite3.connect(queue.path) as db:
        db.execute('DROP TRIGGER heavy_transition_owner_insert');db.execute('DROP TABLE heavy_transition_owner')
    reopened=HeavyTaskQueue(queue.path)
    assert export_transition_page(reopened,'a',after=0,limit=100,authorize=ALLOW,key=b'x'*32)==before
    with reopened._read_snapshot() as db:
        plan=' '.join(r[3] for r in db.execute('EXPLAIN QUERY PLAN '+_PAGE_SQL,('a',0,100)))
        assert 'SEARCH o USING PRIMARY KEY (owner=? AND seq>?)' in plan and 'SCAN t' not in plan
        with pytest.raises(sqlite3.OperationalError):db.execute('DELETE FROM heavy_transition_owner')
    reopened.cancel('a',a['task_id']);p=export_transition_page(reopened,'a',after=before['next_after'],limit=100,authorize=ALLOW,key=b'x'*32)
    assert [e['status'] for e in p['events']]==['cancelled']


def test_nonterminal_page_never_loads_terminal_artifact(queue):
    a=queue.submit('a','one','query');c=queue.claim('w',authorize=ALLOW);r,artifact=evidence(a['task_id']);queue.finish('w',a['task_id'],c['claim_token'],r,authorize=ALLOW,artifact=artifact)
    with sqlite3.connect(queue.path) as db:db.execute("UPDATE heavy_artifact SET payload='[]'")
    p=export_transition_page(queue,'a',after=0,limit=2,authorize=ALLOW,key=b'x'*32)
    assert [e['status'] for e in p['events']]==['queued','running']
    with pytest.raises(QueueUnavailable):export_transition_page(queue,'a',after=p['next_after'],limit=2,authorize=ALLOW,key=b'x'*32)
