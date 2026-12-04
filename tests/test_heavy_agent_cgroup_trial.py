from copy import deepcopy
import importlib.util
from pathlib import Path

spec=importlib.util.spec_from_file_location("trial",Path(__file__).parents[1]/"scripts/heavy_agent_lenovo_cgroup_trial.py")
trial=importlib.util.module_from_spec(spec);spec.loader.exec_module(trial)

def sample(pid,inv):
    return dict(pid=pid,invocation=inv,members=[pid],swap_max="0",
        swap_bytes=0,process_swap_kib=0,memory_max=str(128*2**20),
        memory_current=40*2**20,available_bytes=4*2**30)

def evidence():
    return dict(status="pass",before=sample(1,"a"*32),after=sample(2,"b"*32),
        fixture_stopped=True,production_identity_unchanged=True,
        model_reload_verified=False,admission_granted=False)

def test_accept_exact_bounded_fixture():
    assert trial.verified(evidence())

def test_reject_false_positive_results():
    for key,value in (("fixture_stopped",False),("production_identity_unchanged",False),
        ("model_reload_verified",True),("admission_granted",True)):
        d=evidence();d[key]=value
        assert not trial.verified(d)
    for key,value in (("swap_max","max"),("swap_bytes",1),("process_swap_kib",False),
        ("memory_current",0),("available_bytes",1),("members",[2,3])):
        d=evidence();d["after"][key]=value
        assert not trial.verified(d)
    d=evidence();d["after"]=deepcopy(d["before"])
    assert not trial.verified(d)
