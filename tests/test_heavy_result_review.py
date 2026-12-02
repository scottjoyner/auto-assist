import json,time
from dataclasses import replace
import pytest
from assistx.heavy_result_review import IndependentModelReview
from assistx.heavy_queued_executor import QueuedHeavyExecutor
from assistx.heavy_task_worker import run_one
from assistx.heavy_worker_loop import ReadTool
from assistx.lfm3_admitted_runner import RuntimePin,AdmittedTarget,BrokerResult
from test_heavy_task_queue import queue,ALLOW

P=AdmittedTarget(RuntimePin('primary','r1','m1','sha256:'+'a'*64),'ornith',1,int(time.time()*1000)+600000)
V=AdmittedTarget(RuntimePin('review','r2','m2','sha256:'+'b'*64),'review-model',1,int(time.time()*1000)+600000)

def primary(t,b,s):
    return BrokerResult(t,'{"action":"final","answer":"11"}','stop','primary-receipt',True)

def reviewer(complete,tokenize=lambda _:100,pin=V.pin,authorize_disclosure=lambda *_:True):
    return IndependentModelReview(pin=pin,resolve=lambda _:V,complete=complete,tokenize=tokenize,context_tokens=131072,authorize_disclosure=authorize_disclosure)

def executor(review):
    return QueuedHeavyExecutor(pin=P.pin,resolve=lambda _:P,complete=primary,tokenize=lambda _:100,context_provider=lambda o,q:('original authorized context',{'read':ReadTool('required',lambda:{'ready':8,'blocked':3},required=True)}),authorize_owner=ALLOW,reviewer=review)

@pytest.mark.parametrize('verdict,status',[('supported','completed'),('contradicted','partial'),('insufficient','partial')])
def test_second_model_reviews_same_snapshot_and_preserves_receipts(queue,verdict,status):
    a=queue.submit('a','1','sum counts')
    def complete(t,b,s):
        assert t==V and b['chat_template_kwargs']=={'enable_thinking':False}
        p=json.loads(b['messages'][1]['content']);assert p['context']=='original authorized context' and p['candidate']=='11' and p['observations'][0]['data']=={'ready':8,'blocked':3}
        return BrokerResult(t,json.dumps({'verdict':verdict,'finding':'Check counts.'}),'stop','review-receipt',False)
    r=run_one(queue,'w',authorize_worker=ALLOW,authorize_owner=ALLOW,ready=lambda:True,execute=executor(reviewer(complete)))
    assert r['status']==status
    artifact=queue.artifact('a',a['task_id'])['artifact'];assert artifact['receipts']==['primary-receipt','review-receipt']
    review=artifact['observations'][-1]['data'];assert review['verdict']==verdict and review['reviewer_artifact']==V.pin.artifact_fingerprint and len(review['evidence_sha256'])==64
    assert verdict in artifact['answer']
    assert queue.artifact('b',a['task_id']) is None

def test_review_context_limit_returns_partial_without_dispatch(queue):
    a=queue.submit('a','1','sum counts')
    r=run_one(queue,'w',authorize_worker=ALLOW,authorize_owner=ALLOW,ready=lambda:True,execute=executor(reviewer(lambda *_:pytest.fail('oversized reviewer dispatch'),lambda _:131072)))
    assert r['status']=='partial'
    artifact=queue.artifact('a',a['task_id'])['artifact'];assert artifact['receipts']==['primary-receipt'];assert artifact['observations'][-1]['data']['reason']=='review_context_budget'

def test_same_artifact_or_node_cannot_claim_independent_review():
    for pin in [replace(V.pin,artifact_fingerprint=P.pin.artifact_fingerprint),replace(V.pin,node_id=P.pin.node_id),replace(V.pin,runtime_instance_id=P.pin.runtime_instance_id)]:
        with pytest.raises(ValueError):executor(reviewer(lambda *_:None,pin=pin))

def test_ambiguous_reviewer_dispatch_holds(queue):
    a=queue.submit('a','1','sum counts')
    def fail(*_):raise TimeoutError()
    r=run_one(queue,'w',authorize_worker=ALLOW,authorize_owner=ALLOW,ready=lambda:True,execute=executor(reviewer(fail)))
    assert r['status']=='hold' and queue.artifact('a',a['task_id']) is None

def test_invalid_review_output_not_published_as_supported(queue):
    a=queue.submit('a','1','sum counts')
    r=run_one(queue,'w',authorize_worker=ALLOW,authorize_owner=ALLOW,ready=lambda:True,execute=executor(reviewer(lambda t,*_:BrokerResult(t,'{"verdict":"supported","finding":"<think>private</think>"}','stop','review-receipt',False))))
    assert r['status']=='partial'
    artifact=queue.artifact('a',a['task_id'])['artifact'];assert artifact['observations'][-1]['data']['reason']=='review_invalid_output' and 'private' not in str(artifact)

@pytest.mark.parametrize('policy',[None,lambda *_:False,lambda *_:1])
def test_review_disclosure_denied_before_even_tokenizer(queue,policy):
    a=queue.submit('a','1','sum counts')
    r=run_one(queue,'w',authorize_worker=ALLOW,authorize_owner=ALLOW,ready=lambda:True,execute=executor(reviewer(lambda *_:pytest.fail('review dispatch'),lambda *_:pytest.fail('tokenizer disclosure'),authorize_disclosure=policy)))
    assert r['status']=='partial'
    artifact=queue.artifact('a',a['task_id'])['artifact'];assert artifact['receipts']==['primary-receipt'];assert artifact['observations'][-1]['data']['reason']=='review_disclosure_denied'


def test_review_disclosure_revocation_after_tokenization(queue):
    a=queue.submit('a','1','sum counts');allowed=[True]
    def permit(owner,target,payload):
        assert owner=='a' and target==V and json.loads(payload)['context']=='original authorized context'
        return allowed[0]
    def tokenize(_):allowed[0]=False;return 100
    r=run_one(queue,'w',authorize_worker=ALLOW,authorize_owner=ALLOW,ready=lambda:True,execute=executor(reviewer(lambda *_:pytest.fail('revoked dispatch'),tokenize,authorize_disclosure=permit)))
    assert r['status']=='partial' and queue.artifact('a',a['task_id'])['artifact']['receipts']==['primary-receipt']


def test_review_disclosure_revocation_after_dispatch_holds(queue):
    a=queue.submit('a','1','sum counts');allowed=[True]
    def complete(t,*_):allowed[0]=False;return BrokerResult(t,'{"verdict":"supported","finding":"ok"}','stop','review-receipt',False)
    r=run_one(queue,'w',authorize_worker=ALLOW,authorize_owner=ALLOW,ready=lambda:True,execute=executor(reviewer(complete,authorize_disclosure=lambda *_:allowed[0])))
    assert r['status']=='hold' and queue.artifact('a',a['task_id']) is None


def test_decoded_review_reasoning_is_never_persisted(queue):
    a=queue.submit('a','1','sum counts')
    r=run_one(queue,'w',authorize_worker=ALLOW,authorize_owner=ALLOW,ready=lambda:True,execute=executor(reviewer(lambda t,*_:BrokerResult(t,r'{"verdict":"supported","finding":"\u003cthink\u003eprivate\u003c/think\u003e"}','stop','review-receipt',False))))
    assert r['status']=='partial' and 'private' not in str(queue.artifact('a',a['task_id']))
