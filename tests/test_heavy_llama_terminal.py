import copy,time
import pytest
from assistx.heavy_llama_terminal import terminal_from_llama,slot_request
from assistx.lfm3_admitted_runner import RuntimePin,AdmittedTarget
from assistx.lfm3_agent_canary import ToolUnavailable
T=AdmittedTarget(RuntimePin('x1','r1','m1','sha256:'+'a'*64),'ornith-shadow-r9700',1,int(time.time()*1000)+60000)
R={'model':T.provider_model,'choices':[{'finish_reason':'stop','message':{'role':'assistant','content':'{"answer":"HOLD","evidence_id":"R-14"}','reasoning_content':'private'}}],'__verbose':{'id_slot':0,'stop':True,'truncated':False,'prompt':'private context'}}
def test_terminal_keeps_exact_slot_but_not_verbose_prompt_or_reasoning():
    r=terminal_from_llama(T,R,0);assert r.physical_slot==0 and r.terminal and r.reasoning_present and 'private' not in repr(r)
@pytest.mark.parametrize('change',[{'id_slot':1},{'id_slot':False},{'stop':False},{'truncated':True}])
def test_invalid_terminal_is_rejected(change):
    r=copy.deepcopy(R);r['__verbose'].update(change)
    with pytest.raises(ToolUnavailable):terminal_from_llama(T,r,0)
def test_slot_owned_by_broker():
    assert slot_request({'stream':False},1,2)=={'stream':False,'id_slot':1,'verbose':True}
    for b in ({'stream':False,'id_slot':0},{'stream':False,'verbose':True},{'stream':True}):
        with pytest.raises(ToolUnavailable):slot_request(b,1,2)
