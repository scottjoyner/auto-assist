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
