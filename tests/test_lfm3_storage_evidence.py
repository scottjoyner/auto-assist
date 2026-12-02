import json
import subprocess
import pytest
from assistx.lfm3_storage_evidence import Volume, collect_storage, render_storage, capacity, storage_intent
from assistx.lfm3_fleet_evidence import operational_requirements, render_fleet_report
from assistx.lfm3_standard_agent import Limits, run_standard_agent
from assistx.lfm3_agent_canary import Tool
from assistx.mobile_standard_agent import StandardAgentResponse

NAS=Volume("NAS share","/nas",("cifs",))
def mounts(*rows):
    return json.dumps({"filesystems":[{"target":"/nas","fstype":fs,"id":i,"maj:min":"0:60"} for fs,i in rows]})
DF="size used avail use% target\n1000 700 300 70% /nas\n"
def runner(*results):
    outputs=iter(results)
    calls=[]
    def run(*args):
        calls.append(args)
        value=next(outputs)
        if isinstance(value,Exception):raise value
        return value
    return run,calls

def test_concrete_mount_and_capacity():
    run,calls=runner(mounts(("autofs",1),("cifs",2)),DF,mounts(("cifs",2)))
    r=collect_storage({},run=run,volumes=(NAS,))
    assert r["volumes"][0]["status"]=="measured"
    assert r["volumes"][0]["available_bytes"]==300
    assert len(calls)==3

def test_autofs_only_never_runs_df():
    run,calls=runner(mounts(("autofs",1)))
    r=collect_storage({},run=run,volumes=(NAS,))
    assert r["volumes"][0]["reason"]=="expected_mount_missing"
    assert len(calls)==1 and "available_bytes" not in r["volumes"][0]

def test_changed_mount_drops_capacity():
    run,_=runner(mounts(("cifs",2)),DF,mounts(("cifs",3)))
    r=collect_storage({},run=run,volumes=(NAS,))
    assert r["volumes"][0]["reason"]=="mount_changed"
    assert "available_bytes" not in r["volumes"][0]

def test_local_root_fallback_rejected():
    run,_=runner(mounts(("cifs",2)),DF.replace("/nas","/"))
    r=collect_storage({},run=run,volumes=(NAS,))
    assert r["volumes"][0]["status"]=="unavailable"

def test_timeout_no_false_zero():
    run,_=runner(mounts(("cifs",2)),subprocess.TimeoutExpired("df",3))
    r=collect_storage({},run=run,volumes=(NAS,))
    assert r["volumes"][0]["reason"]=="timeout"
    answer,partial=render_storage([{"action":"storage_inventory","status":"ok","data":r}],("storage_inventory",))
    assert partial and "unavailable" in answer and "0.00" not in answer

@pytest.mark.parametrize("df", [DF.replace("70%","10%"),DF.replace("300","400"), DF.replace("700","-1"),DF+"extra"])
def test_bad_capacity(df):
    with pytest.raises(ValueError):capacity(df,NAS)

def test_explicit_intent_and_no_unrelated_access():
    assert storage_intent("Check NAS health")
    assert not storage_intent("Delete files from NAS")
    assert operational_requirements("Show disk space")==("storage_inventory",)
    assert operational_requirements("Give me a fleet-wide update including storage and sync queues")==("fleet_status","runtime_health","sync_receipts","storage_inventory")
    r=run_standard_agent("hello",lambda *_:'{"answer":"hello"}',{"storage_inventory":Tool("s",lambda _:pytest.fail("unrequested access"))})
    assert not r["activity"]

def test_storage_response_integration():
    run,_=runner(mounts(("cifs",2)),DF,mounts(("cifs",2)))
    r=run_standard_agent("Check NAS health",lambda *_:'{"action":"final"}',
        {"storage_inventory":Tool("s",lambda _:collect_storage({},run=run,volumes=(NAS,)))},
        required_actions=("storage_inventory",),evidence_renderer=render_fleet_report)
    StandardAgentResponse.model_validate(r)
    assert r["status"]=="completed"
    assert "70%" in r["answer"] and "physical RAID health" in r["answer"]

def test_combined_four_tools_and_limited_scope():
    query="Give me a fleet-wide update including storage and sync queues"
    run,_=runner(mounts(("cifs",2)),DF,mounts(("cifs",2)))
    tools={
        "fleet_status":Tool("f",lambda _:{"nodes":[{"name":"self","presence":"online"}]}),
        "runtime_health":Tool("h",lambda _:{"endpoints":[{"role":"controller","health":"healthy","configured_model":"m"}]}),
        "sync_receipts":Tool("r",lambda _:{"stored_event_count":3,"projection_pending_count":0,"projection_enabled":True}),
        "storage_inventory":Tool("s",lambda _:collect_storage({},run=run,volumes=(NAS,)))}
    r=run_standard_agent(query,lambda *_:'{"action":"final"}',tools,limits=Limits(max_tools=4),
        required_actions=operational_requirements(query),evidence_renderer=render_fleet_report)
    StandardAgentResponse.model_validate(r)
    assert r["status"]=="partial" and r["metrics"]["tool_calls"]==4
    assert "Other fleet nodes' storage was not measured" in r["answer"]
