from dataclasses import replace
import pytest
from assistx.heavy_agent_resource_guard import Sample,Process,ResourceHold,GIB
from assistx.heavy_agent_cgroup_guard import Group,Witness,assess_scoped
P=Process(42,100,0,5)
S=Sample("boot","0000:01:00.0",1_000_000_000,32*GIB,8*GIB,8*GIB,32*GIB,20*GIB,0.,100,200,(P,))
T=replace(S,monotonic_ns=3_000_000_000)
G=Group("/runtime",1,42,((42,100),(43,101)),0,0,100,200,5,0,0,0.)
A=Witness("boot",S.monotonic_ns,(G,))
B=replace(A,sampled_ns=T.monotonic_ns)
def run(b=T,groups=B,**kw):
    return assess_scoped(S,b,A,groups,expected_processes=((42,100),),expected_boot="boot",
                         expected_device=S.device,now_ns=T.monotonic_ns,**kw)
def test_strict_default_not_relaxed():
    r=run(b=replace(T,swap_in_pages=101))
    assert r["status"]=="hold" and not r["background_swap_in_exception"]
def test_bounded_background_in_only():
    r=run(b=replace(T,swap_in_pages=164),allow_background_swap_in=True)
    assert r["status"]=="preflight_only" and r["strict_status"]=="hold"
    assert r["background_swap_in_exception"] and not r["admission_granted"]
@pytest.mark.parametrize("change",[{"swap_out_pages":201},{"swap_in_pages":165},
    {"psi_full_avg10":2.},{"processes":(replace(P,swap_bytes=1),)},
    {"processes":(replace(P,major_faults=6),)}])
def test_host_or_runtime_pressure_never_exempt(change):
    b=replace(T,swap_in_pages=101,**{k:v for k,v in change.items() if k!="swap_in_pages"})
    if "swap_in_pages" in change:b=replace(b,swap_in_pages=change["swap_in_pages"])
    assert run(b=b,allow_background_swap_in=True)["status"]=="hold"
@pytest.mark.parametrize("change",[{"swap_max":None},{"swap_current":1},{"swap_in":101},
    {"swap_out":201},{"major_faults":6},{"oom":1},{"oom_kill":1},{"psi_full_avg10":2.}])
def test_cgroup_activity_never_exempt(change):
    r=run(b=replace(T,swap_in_pages=101),groups=replace(B,groups=(replace(G,**change),)),
          allow_background_swap_in=True)
    assert r["status"]=="hold" and not r["background_swap_in_exception"]
def test_member_or_inode_change():
    for g in (replace(G,members=((42,100),)),replace(G,inode=43)):
        with pytest.raises(ResourceHold):run(groups=replace(B,groups=(g,)),allow_background_swap_in=True)
