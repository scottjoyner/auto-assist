import threading
from dataclasses import replace
import pytest
from assistx.heavy_agent_capacity import Profile
from assistx.parallel_heavy_worker import WorkItem,dispatch_batch
from assistx.lfm3_admitted_runner import AdmissionUnavailable
P=Profile('verified-2x32k','ornith',262144,32768,2,29*2**30,100,100,10,20,True,True,True)
ITEMS=[WorkItem('a','task A','evidence',30000,2048),WorkItem('b','task B','evidence',30000,2048)]
def dispatch(items=ITEMS,profiles=(P,),complete=lambda p,i:{'answer':'ok','receipt':i.task_id}):
    return dispatch_batch(items,profiles,vram_bytes=32*2**30,reserve_bytes=2*2**30,complete=complete,tokenize=lambda *_:30000)
def test_parallel_and_order():
    barrier=threading.Barrier(2,timeout=2)
    def complete(p,i):
        barrier.wait();return {'answer':i.task,'receipt':i.task_id}
    r=dispatch(complete=complete)
    assert r['status']=='completed' and [x['task_id'] for x in r['results']]==['a','b']
def test_partial_not_hidden():
    def complete(p,i):
        if i.task_id=='a':raise RuntimeError('private')
        return {'answer':'ok','receipt':'slot'}
    r=dispatch(complete=complete);assert r['status']=='partial' and 'private' not in str(r)
def test_capacity_and_token_accounting():
    with pytest.raises(AdmissionUnavailable):dispatch(profiles=(replace(P,measured_slots=1),))
    with pytest.raises(ValueError):dispatch(items=[replace(ITEMS[0],prompt_tokens=1)])
    with pytest.raises(AdmissionUnavailable):dispatch(items=[replace(ITEMS[0],output_tokens=4096)])
def test_receipt_required():
    assert dispatch(complete=lambda *_:{'answer':'fake'})['status']=='partial'
