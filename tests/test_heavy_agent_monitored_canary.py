from dataclasses import replace
import time
import pytest
from assistx.heavy_agent_resource_guard import Sample,Process,GIB
from assistx.heavy_agent_cgroup_guard import Group,Witness
from assistx.heavy_agent_monitored_canary import run_monitored

def source(fail_at=None,swap_at=None):
    calls=[0]
    def sample():
        calls[0]+=1
        if calls[0]==fail_at:raise RuntimeError("unavailable")
        now=time.monotonic_ns()
        swap=4096 if calls[0]==swap_at else 0
        p=Process(42,100,swap,0)
        s=Sample("boot","0000:01:00.0",now,32*GIB,8*GIB,8*GIB,32*GIB,20*GIB,0.,0,0,(p,))
        g=Group("/runtime",1,42,((42,100),),0,swap,0,0,0,0,0,0.)
        return s,Witness("boot",now,(g,))
    return sample

def ok():
    return {"status":"verified_canary","admission_granted":False}

def test_clean_execution():
    r=run_monitored(ok,source(),interval=1)
    assert r["status"]=="verified_canary" and r["resource_windows"]==2
def test_preflight_never_dispatches():
    r=run_monitored(lambda:pytest.fail("dispatch"),source(swap_at=2),interval=1)
    assert not r["dispatched"] and r["status"]=="hold"
def test_postflight_invalidates_correct_result():
    r=run_monitored(ok,source(swap_at=3),interval=1)
    assert r["status"]=="hold" and "runtime_swap_resident" in r["resource_blockers"]
def test_postflight_missing_never_retries():
    r=run_monitored(ok,source(fail_at=3),interval=1)
    assert r["status"]=="hold" and r["errors"]==["resource_postflight_unavailable"]
def test_ambiguous_call_never_retries():
    calls=[]
    def fail():
        calls.append(1);raise TimeoutError
    r=run_monitored(fail,source(),interval=1)
    assert r["status"]=="hold" and calls==[1]

def test_functional_and_resource_acceptance_distinguished():
    r=run_monitored(ok,source(swap_at=3),interval=1)
    assert r["functional_pass"] is True and r["resource_pass"] is False
    assert r["status"]=="hold"

def test_wave_guard_sticky_after_violation():
    calls=[]
    def run(gate):
        calls.append(gate())
        calls.append(gate())
        return ok()
    r=run_monitored(run,source(swap_at=3),interval=1,pass_guard=True)
    assert calls==[False,False] and r["status"]=="hold"
