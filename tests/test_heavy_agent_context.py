import hashlib
import json
from dataclasses import replace
import pytest
from assistx.heavy_agent_context import Evidence,Assignment,pack,prepare_context_batch
from assistx.heavy_agent_task_contract import Contract,Requirement
from assistx.heavy_agent_supervisor import PlanRejected
from assistx.heavy_agent_capacity import Profile

NOW=1700000000000
C=Contract("Inspect exact revision, test it; do not deploy.",(
    Requirement("inspect","read","repo","head","sha-A"),
    Requirement("test","test","repo","tests","pass")),("deploy",))
A=Assignment("worker","engineering",("inspect",),("must",),256)
def evidence(i,text,req=("inspect",),priority=0):
    return Evidence(i,"source:"+i,"receipt-"+i,req,text,hashlib.sha256(text.encode()).hexdigest(),NOW,priority)
M=evidence("must","exact source")
O=evidence("extra","x"*6000,priority=100)
U=evidence("unrelated","other task",("test",))
def count(w):return len(w.prompt.encode())
def run(e=(M,O,U),a=A,limit=12000):
    return pack(C,a,e,count,context_limit=limit,now_ms=NOW)
def test_full_contract_and_exact_manifest():
    r=run()
    payload=json.loads(r.work.prompt.split("\n",1)[1])
    assert payload["original_contract"]["request"]==C.request
    assert payload["original_contract"]["forbidden_effects"]==["deploy"]
    assert payload["contract_sha256"]==C.fingerprint
    assert r.included==("extra","must")
    assert r.omitted==(("unrelated","outside_assignment"),)
    assert r.prompt_tokens==count(r.work)
    assert r.prompt_sha256==hashlib.sha256(r.work.prompt.encode()).hexdigest()
def test_optional_whole_block_omission():
    r=run(limit=5000)
    assert r.included==("must",)
    assert ("extra","context_budget") in r.omitted
    assert O.content not in r.work.prompt
@pytest.mark.parametrize("e",[(O,), (replace(M,observed_at_ms=NOW-300001),),
    (replace(M,content="changed"),),(M,replace(O,receipt_id=M.receipt_id)),
    (replace(M,requirement_ids=("test",)),)])
def test_bad_mandatory_or_integrity(e):
    with pytest.raises(PlanRejected):run(e)
def test_no_silent_truncation():
    with pytest.raises(PlanRejected):run(limit=1200)
def test_stale_optional():
    r=run((M,replace(O,observed_at_ms=NOW+1)))
    assert r.omitted==(("extra","stale_or_future"),)
def test_invalid_tokenizer():
    with pytest.raises(PlanRejected):
        pack(C,A,(M,),lambda w:True,context_limit=10000,now_ms=NOW)
def test_profile_specific_context_selection():
    p=Profile("short","ornith",262144,5000,2,10*2**30,99,100,10.,5.,True,True,True)
    q=replace(p,profile_id="long",model="inkling",measured_context_per_slot=12000,
              successful_tasks_per_minute=3.)
    args=dict(parallel=1,vram_bytes=32*2**30,reserve_bytes=2*2**30,now_ms=NOW)
    chosen,planned,bundles=prepare_context_batch(C,[A],[M,O],[p,q],lambda p,w:count(w),**args)
    assert chosen==q and bundles[0].included==("extra","must")
    assert planned[0].prompt_tokens==count(planned[0].work)
def test_unqualified_model_not_selected():
    p=Profile("short","ornith",262144,5000,2,10*2**30,99,100,10.,5.,True,True,True)
    q=replace(p,profile_id="long",measured_context_per_slot=12000,context_verified=False)
    chosen,_,_=prepare_context_batch(C,[A],[M,O],[p,q],lambda p,w:count(w),
        parallel=1,vram_bytes=32*2**30,reserve_bytes=2*2**30,now_ms=NOW)
    assert chosen==p
