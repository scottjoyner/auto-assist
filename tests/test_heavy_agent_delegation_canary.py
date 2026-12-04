import json
import pytest
from assistx.heavy_agent_delegation_canary import run, CONTROLLER, SPECIALIST
from assistx.heavy_agent_benchmark import extraction_task

class Controller:
    def __init__(self,action="delegate"):
        self.action=action
        self.calls=0
        self.reasoning=False
    def __call__(self,path,body=None):
        if path=="/v1/models":return {"data":[{"id":CONTROLLER}]}
        if path=="/slots":return [{"id":0,"n_ctx":8192,"is_processing":False}]
        assert path=="/v1/chat/completions"
        self.calls+=1
        return {"model":CONTROLLER,"choices":[{"finish_reason":"stop","message":{
            "content":json.dumps({"action":self.action}),"reasoning_content":self.reasoning}}],
            "usage":{"prompt_tokens":100,"completion_tokens":5}}

class Worker:
    def __init__(self,wrong=False):
        self.calls=0;self.wrong=wrong
    def __call__(self,path,body=None):
        if path=="/v1/models":return {"data":[{"id":SPECIALIST}]}
        if path=="/props":return {"model_alias":SPECIALIST,"chat_template":"template",
                                  "total_slots":1,"endpoint_slots":True,"is_sleeping":False}
        if path=="/slots":return [{"id":0,"n_ctx":4096,"is_processing":False}]
        if path=="/apply-template":
            assert body["messages"][0]["content"]==extraction_task(0,150).prompt
            return {"prompt":"rendered"}
        if path=="/tokenize":return {"tokens":[1]*2600}
        assert path=="/completion"
        self.calls+=1
        assert body["id_slot"]==0 and len(body["prompt"])==2600
        actual=extraction_task(0,150).expected
        if self.wrong:actual["records"][0]["units"]+=1
        return {"model":SPECIALIST,"id_slot":0,"stop":True,"truncated":False,"stop_type":"eos",
            "tokens_evaluated":2600,"tokens_predicted":85,"content":json.dumps(actual)}

def test_live_shape_delegation_verified():
    c,w=Controller(),Worker()
    r=run(c,w)
    assert r["status"]=="verified" and not r["admission_granted"]
    assert r["controller_route_correct"] and c.calls==w.calls==1
    assert r["response"]["answer"]=="Verified synthetic selected-record total: 689."
def test_wrong_final_proposal_corrected_not_credited():
    r=run(Controller("final"),Worker())
    assert r["status"]=="verified" and r["required_action_override"] and not r["controller_route_correct"]
def test_wrong_worker_answer_hold():
    r=run(Controller(),Worker(wrong=True))
    assert r["status"]=="hold" and r["response"]["verification"]["status"]!="verified"
@pytest.mark.parametrize("action",["fleet_status","unknown"])
def test_unapproved_action_never_dispatch(action):
    w=Worker();r=run(Controller(action),w)
    assert r["status"]=="hold" and w.calls==0
def test_reasoning_controller_never_dispatch():
    c=Controller();c.reasoning=True;w=Worker()
    assert run(c,w)["status"]=="hold" and w.calls==0
