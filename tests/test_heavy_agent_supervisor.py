from dataclasses import replace
from threading import Barrier
import pytest
from assistx.heavy_agent_capacity import Profile
from assistx.heavy_agent_supervisor import Work,Completion,PlanRejected,prepare,execute

P=Profile("ornith-128k-2","ornith",262144,131072,2,28*2**30,99,100,5.,20.,True,True,True)
W=(Work("a","engineering","source A",8192),Work("b","research","source B",4096))
K=dict(parallel=2,vram_bytes=32*2**30,reserve_bytes=2*2**30)
def count(p,w): return 100000
def reply(p,t,deadline):
    return Completion(t.work.task_id,p.profile_id,p.model,"Full heavy answer",t.prompt_tokens,100,
                      True,"stop","receipt-"+t.work.task_id)

def test_parallel_calls_and_full_answer_preservation():
    barrier=Barrier(2)
    def broker(*args):
        barrier.wait(timeout=2)
        return reply(*args)
    r=execute(W,[P],count,broker,lambda w,r:True,**K)
    assert r["status"]=="verified" and not r["admission_granted"]
    assert [x["answer"] for x in r["results"]]==["Full heavy answer"]*2

def test_reject_context_including_output_and_reserve():
    with pytest.raises(PlanRejected):
        prepare(W,[P],lambda p,w:125000,**K)

def test_profile_specific_tokenizer():
    q=replace(P,profile_id="inkling",model="inkling",successful_tasks_per_minute=10.)
    p,_=prepare(W,[P,q],lambda p,w:150000 if p.model=="inkling" else 100000,**K)
    assert p==P

@pytest.mark.parametrize("changes",[{"terminal":False},{"finish_reason":"length"},
    {"profile_id":"other"},{"prompt_tokens":500},{"answer":"<think>secret</think> answer"},
    {"completion_tokens":9000},{"model":"other"}])
def test_reject_bad_receipt(changes):
    r=execute(W,[P],count,lambda *args:replace(reply(*args),**changes),lambda w,r:True,**K)
    assert all(x["status"]=="blocked" for x in r["results"])

def test_no_self_certification():
    r=execute(W,[P],count,reply,lambda w,r:None,**K)
    assert r["status"]=="partial" and all(x["status"]=="unverified" for x in r["results"])

def test_duplicate_receipt_fails():
    r=execute(W,[P],count,lambda *args:replace(reply(*args),slot_receipt="duplicate"),lambda w,r:True,**K)
    assert all(x["reason"]=="duplicate_receipt" for x in r["results"])

def test_no_retries():
    calls=[]
    def broker(p,t,d):
        calls.append(t.work.task_id)
        raise TimeoutError()
    r=execute(W,[P],count,broker,lambda w,r:True,**K)
    assert sorted(calls)==["a","b"] and r["status"]=="partial"

def test_reasoning_mode_and_token_budget():
    def r(*args):return replace(reply(*args),reasoning_tokens=50)
    strict=execute(W,[P],count,r,lambda *_:True,**K)
    assert strict["status"]=="partial"
    isolated=execute(W,[replace(P,reasoning_mode="isolated")],count,r,lambda *_:True,**K)
    assert isolated["status"]=="verified"
    assert all(x["reasoning_tokens"]==50 for x in isolated["results"])
    with pytest.raises(PlanRejected):
        prepare(W,[replace(P,reasoning_mode="unknown")],count,**K)
