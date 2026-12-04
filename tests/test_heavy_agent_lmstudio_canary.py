from copy import deepcopy
import json
import time
import pytest
from assistx.heavy_agent_lmstudio_canary import config_snapshot,distinct_task,run,CanaryHold

MODEL="ornith"
def config():
    return {"models":[{"key":MODEL,"type":"llm","max_context_length":262144,
        "loaded_instances":[{"id":MODEL,"config":{"context_length":262144,"parallel":16,
            "speculative_draft_mtp":False,"offload_kv_cache_to_gpu":False,"flash_attention":True}}]}]}
def test_config_fingerprint_not_capacity():
    a=config_snapshot(config(),MODEL)
    c=config();c["models"][0]["loaded_instances"][0]["config"]["parallel"]=2
    assert a.fingerprint!=config_snapshot(c,MODEL).fingerprint
    assert a.parallel_configured==16 and not a.mtp_enabled
@pytest.mark.parametrize("k,v",[("parallel",True),("context_length",0),("offload_kv_cache_to_gpu",1)])
def test_malformed_config(k,v):
    c=config();c["models"][0]["loaded_instances"][0]["config"][k]=v
    with pytest.raises(CanaryHold):config_snapshot(c,MODEL)
def test_tasks_differ():
    assert distinct_task(1,120)!=distinct_task(2,120)
    assert distinct_task(1,120)==distinct_task(1,120)
class Server:
    def __init__(self,wrong=False,drift=False):
        self.wrong=wrong;self.drift=drift;self.inspections=0
    def __call__(self,path,body,deadline):
        if path=="/api/v1/models":
            self.inspections+=1
            c=config()
            if self.drift and self.inspections>1:c["models"][0]["loaded_instances"][0]["config"]["parallel"]=1
            return c
        t=next(distinct_task(i,120) for i in (1,2) if distinct_task(i,120).prompt==body["messages"][0]["content"])
        time.sleep(.03)
        answer=deepcopy(t.expected)
        if self.wrong:answer["records"][0]["units"]+=1
        return {"model":MODEL,"choices":[{"finish_reason":"stop","message":{
            "content":json.dumps(answer),"reasoning_content":"hidden"}}],"usage":{
            "prompt_tokens":2200,"completion_tokens":100,"total_tokens":2300,
            "completion_tokens_details":{"reasoning_tokens":40}}}
def test_concurrent_http_requests_not_physical_admission():
    r=run(Server(),model=MODEL,seed=1,records=120,concurrency=2)
    assert r["status"]=="verified_canary" and r["passes"]==2
    assert r["client_request_overlap_seconds"]>0
    assert not r["physical_slots_verified"] and not r["admission_granted"]
    assert "hidden" not in repr(r)
@pytest.mark.parametrize("server",[Server(wrong=True),Server(drift=True)])
def test_failure_and_configuration_drift_hold(server):
    assert run(server,model=MODEL,seed=1,records=120)["status"]=="hold"

def test_matched_suite_across_concurrency_levels():
    a=run(Server(),model=MODEL,seed=1,records=120,concurrency=1,jobs=2)
    b=run(Server(),model=MODEL,seed=1,records=120,concurrency=2,jobs=2)
    assert a["suite_sha256"]==b["suite_sha256"]
    assert a["passes"]==b["passes"]==2
    assert a["case_sha256"]==b["case_sha256"]
    assert a["client_request_overlap_seconds"]==0
def test_later_wave_blocked():
    calls=[]
    def gate():
        calls.append(1)
        return len(calls)==1
    r=run(Server(),model=MODEL,seed=1,records=120,concurrency=1,jobs=2,before_wave=gate)
    assert r["status"]=="hold" and r["jobs_attempted"]==1
    assert r["stop_reason"]=="resource_wave_hold"
