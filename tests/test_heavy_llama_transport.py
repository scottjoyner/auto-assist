import time
import pytest
from assistx.heavy_llama_transport import HeavyLlamaTransport
from assistx.lfm3_admitted_runner import RuntimePin,AdmittedTarget
from assistx.lfm3_agent_canary import ToolUnavailable
T=AdmittedTarget(RuntimePin('x1','r','m','sha256:'+'a'*64),'ornith',1,int(time.time()*1000)+60000)
B={'model':'ornith','stream':False}
def response():return {'model':'ornith','fleet_slot_receipt':{'id_slot':1,'terminal':True,'truncated':False},'choices':[{'finish_reason':'stop','message':{'role':'assistant','content':'{"answer":"ok"}','reasoning_content':'private'}}]}
def test_pins_physical_slot_and_strips_reasoning():
    def request(path,body,seconds):
        assert path=='/v1/chat/completions' and body['id_slot']==1 and body['n']==1
        return response()
    r=HeavyLlamaTransport(request,runtime_identity=lambda _:True)(T,B,30,1)
    assert r.physical_slot==1 and r.reasoning_present and 'private' not in str(r)
@pytest.mark.parametrize('change',[{'fleet_slot_receipt':None},{'fleet_slot_receipt':{'id_slot':0,'terminal':True,'truncated':False}},{'fleet_slot_receipt':{'id_slot':1,'terminal':True,'truncated':True}},{'model':'wrong'},{'choices':[]}])
def test_fail_closed_on_unattested_or_truncated_response(change):
    with pytest.raises(ToolUnavailable):HeavyLlamaTransport(lambda *_:{**response(),**change},runtime_identity=lambda _:True)(T,B,30,1)
def test_no_model_supplied_slot_override():
    with pytest.raises(ToolUnavailable):HeavyLlamaTransport(lambda *_:pytest.fail('dispatch'),runtime_identity=lambda _:True)(T,{**B,'id_slot':0},30,1)
