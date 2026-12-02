import copy
import json
import time
from dataclasses import replace

import pytest
from assistx.lfm3_admitted_runner import RuntimePin, AdmittedRunner, BrokerResult, resolve_target, AdmissionUnavailable
from assistx.lfm3_agent_canary import ToolUnavailable
from assistx.mobile_standard_agent import StandardAgentResponse

CONTROLLER = RuntimePin("controller","r1","m1","sha256:"+"a"*64)
WORKER = RuntimePin("worker","r2","m2","sha256:"+"b"*64)

def snapshot():
    now=int(time.time()*1000)
    return {"schema_version":"2","source":"assistx","generated_at_ms":now-100,
        "expires_at_ms":now+60000,"generation":7,"providers":[
            {"enabled":True,"node_id":p.node_id,"runtime_instance_id":p.runtime_instance_id,
             "quota_class":"local","parallel_slots":1,"models":[
                 {"model_instance_id":p.model_instance_id,"artifact_fingerprint":p.artifact_fingerprint,
                  "provider_model":p.model_instance_id,"capabilities":["chat","local_only","structured_output","thinking_control"]}
             ]} for p in (CONTROLLER,WORKER)]}

def policy():
    return {p.node_id:{"allow_agent_runtime":True,"worker_mode":"inference"} for p in (CONTROLLER,WORKER)}

def test_exact_identity():
    target=resolve_target(snapshot(),policy(),CONTROLLER)
    assert target.provider_model=="m1"
    assert target.generation==7

@pytest.mark.parametrize("kind",["expired","future","wrong_source","wrong_generation","wrong_fingerprint","missing_capability","no_slots","cloud","duplicate","disabled","policy","observer"])
def test_deny(kind):
    doc=snapshot(); pol=policy(); p=doc["providers"][0]; m=p["models"][0]
    if kind=="expired":doc["expires_at_ms"]=0
    if kind=="future":doc["generated_at_ms"]+=1000000
    if kind=="wrong_source":doc["source"]="other"
    if kind=="wrong_generation":doc["generation"]=True
    if kind=="wrong_fingerprint":m["artifact_fingerprint"]="sha256:"+"c"*64
    if kind=="missing_capability":m["capabilities"].remove("thinking_control")
    if kind=="no_slots":p["parallel_slots"]=0
    if kind=="cloud":p["quota_class"]="cloud"
    if kind=="duplicate":doc["providers"].append(copy.deepcopy(p))
    if kind=="disabled":p["enabled"]=False
    if kind=="policy":pol["controller"]["allow_agent_runtime"]=False
    if kind=="observer":pol["controller"]["worker_mode"]="observer_only"
    with pytest.raises(AdmissionUnavailable):resolve_target(doc,pol,CONTROLLER)

def make_runner(doc, broker, pol=None):
    return AdmittedRunner(controller=CONTROLLER,worker=WORKER,projection=lambda:doc,
                          policy=lambda:policy() if pol is None else pol,broker=broker,evidence_tools={})

def test_broker_contract_and_delegation():
    doc=snapshot(); calls=[]
    def broker(target,body):
        calls.append((target,body))
        assert body["chat_template_kwargs"]=={"enable_thinking":False}
        assert body["stream"] is False
        key=body["response_format"]["json_schema"]["schema"]["required"][0]
        if key=="action":
            actions=body["response_format"]["json_schema"]["schema"]["properties"]["action"]["enum"]
            content={"action":"delegate" if "delegate" in actions else "final"}
        elif key=="integer_result":
            assert target.pin==WORKER
            content={"integer_result":5050}
        else:content={"answer":"5050"}
        return BrokerResult(target,json.dumps(content),"stop","trusted-slot",False)
    runner=make_runner(doc,broker)
    assert runner.ready()
    r=runner("Delegate this calculation to the other worker: sum integers 1 to 100.")
    StandardAgentResponse.model_validate(r)
    assert r["verification"]["status"]=="verified"
    assert "5,050" in r["answer"]
    assert [t.pin for t,_ in calls]==[CONTROLLER,WORKER,CONTROLLER]

def test_no_broker_when_unadmitted():
    doc=snapshot();doc["providers"]=[]
    runner=make_runner(doc,lambda *_:pytest.fail("must not call"))
    assert not runner.ready()
    with pytest.raises(AdmissionUnavailable):runner("hello")

@pytest.mark.parametrize("field,value",[("slot_receipt",""),("finish_reason","length"),("reasoning_present",True),("content","<think>private</think>")])
def test_invalid_broker_receipts(field,value):
    doc=snapshot()
    def broker(target,body):
        return replace(BrokerResult(target,'{"answer":"ok"}',"stop","slot",False),**{field:value})
    runner=make_runner(doc,broker)
    with pytest.raises(ToolUnavailable):
        runner._complete(CONTROLLER,"system","query",runner._schema("answer",{"type":"string"}))

def test_revocation_during_call():
    doc=snapshot()
    def broker(target,body):
        doc["providers"]=[]
        return BrokerResult(target,'{"answer":"ok"}',"stop","slot",False)
    runner=make_runner(doc,broker)
    with pytest.raises(AdmissionUnavailable):
        runner._complete(CONTROLLER,"system","query",runner._schema("answer",{"type":"string"}))

def test_generation_change_during_call():
    doc=snapshot()
    def broker(target,body):
        doc["generation"]+=1
        return BrokerResult(target,'{"answer":"ok"}',"stop","slot",False)
    runner=make_runner(doc,broker)
    with pytest.raises(ToolUnavailable):
        runner._complete(CONTROLLER,"system","query",runner._schema("answer",{"type":"string"}))
