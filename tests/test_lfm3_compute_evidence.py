import copy
import subprocess
import pytest
from assistx.lfm3_compute_evidence import validate_sample,collect_compute,render_compute,compute_intent
from assistx.lfm3_standard_agent import run_standard_agent, Limits
from assistx.lfm3_fleet_evidence import operational_requirements,render_fleet_report
from assistx.lfm3_agent_canary import Tool
from assistx.mobile_standard_agent import StandardAgentResponse

def sample():
    return {"hostname":"node1","memory":{"MemTotal":16*2**30,"MemAvailable":8*2**30,
              "SwapTotal":4*2**30,"SwapFree":2**30},"logical_cpus":8,"load1":1.2,
            "gpus":[{"vendor":"0x1002","device":"0x67df","vram_total":8*2**30,
                     "vram_used":2**30,"busy":0}]}

def test_valid_sample():
    r=validate_sample(sample(),"NODE1")
    assert r["gpus"][0]["busy"]==0 and r["logical_cpus"]==8

@pytest.mark.parametrize("field,value",[("hostname","other"),("logical_cpus",True),
    ("load1",float("nan")),("load1",-1),("gpus",[{"vendor":"invalid","device":"0x67df"}])])
def test_bad_sample(field,value):
    s=sample();s[field]=value
    with pytest.raises(ValueError):validate_sample(s,"node1")

def test_memory_bounds():
    s=sample();s["memory"]["MemAvailable"]=s["memory"]["MemTotal"]+1
    with pytest.raises(ValueError):validate_sample(s,"node1")

def test_gpu_bounds():
    s=sample();s["gpus"][0]["busy"]=101
    with pytest.raises(ValueError):validate_sample(s,"node1")
    s=sample();s["gpus"][0]["vram_used"]=s["gpus"][0]["vram_total"]+1
    with pytest.raises(ValueError):validate_sample(s,"node1")

def test_unknown_gpu_is_not_zero():
    s=sample();s["gpus"][0]["busy"]=None;s["gpus"][0]["vram_used"]=None
    r=collect_compute({},roster=(("Node","node1",None),),probe=lambda _:s)
    ans,partial=render_compute([{"action":"compute_inventory","status":"ok","data":r}],("compute_inventory",))
    assert "VRAM unknown; GPU busy unknown" in ans
    assert not partial # inventory succeeded, optional kernel fields unavailable

def test_partial_roster():
    def probe(target):
        if target=="offline":raise subprocess.TimeoutExpired("probe",5)
        return sample()
    r=collect_compute({},roster=(("Node","node1",None),("Offline","node2","offline")),probe=probe)
    assert r["nodes"][1]["reason"]=="timeout"
    ans,partial=render_compute([{"action":"compute_inventory","status":"ok","data":r}],("compute_inventory",))
    assert partial and "Offline" in ans and "unavailable" in ans

def test_unauthorized_tool_not_exposed():
    assert compute_intent("Check fleet compute capacity")
    assert not compute_intent("Start a model on node1")
    r=run_standard_agent("Hello",lambda *_:'{"answer":"Hello"}',
        {"compute_inventory":Tool("compute",lambda _:pytest.fail("unrequested probe"))})
    assert not r["activity"]

def test_direct_response():
    q="Check fleet compute capacity"
    r=run_standard_agent(q,lambda *_:'{"action":"final"}',
        {"compute_inventory":Tool("compute",lambda a:collect_compute(a,roster=(("Node","node1",None),),probe=lambda _:sample()))},
        required_actions=operational_requirements(q),evidence_renderer=render_fleet_report)
    StandardAgentResponse.model_validate(r)
    assert r["status"]=="completed" and "8.0/16.0 GiB available" in r["answer"]
    assert r["verification"]["status"]=="not_checked"

def test_compound_over_budget_is_not_silent():
    q="Give me a fleet-wide status update including storage, compute and sync queues"
    required=operational_requirements(q)
    assert len(required)==5
    tools={
        "fleet_status":Tool("fleet",lambda _:{"nodes":[{"name":"self","presence":"online"}]}),
        "runtime_health":Tool("runtime",lambda _:{"endpoints":[{"role":"controller","health":"healthy","configured_model":"m"}]}),
        "sync_receipts":Tool("sync",lambda _:{"stored_event_count":1,"projection_pending_count":0,"projection_enabled":True}),
        "storage_inventory":Tool("storage",lambda _:{"node":"node","observed_at":"now","volumes":[]}),
        "compute_inventory":Tool("compute",lambda _:pytest.fail("over budget"))}
    r=run_standard_agent(q,lambda *_:'{"action":"final"}',tools,limits=Limits(max_tools=4),
        required_actions=required,evidence_renderer=render_fleet_report)
    StandardAgentResponse.model_validate(r)
    assert r["status"]=="partial" and r["stop_reason"]=="tool_budget"
    assert "Configured compute evidence unavailable" in r["answer"]

def test_duplicate_labels_rejected():
    with pytest.raises(ValueError):collect_compute({},roster=(("Node","a",None),("Node","b",None)),probe=lambda _:sample())
