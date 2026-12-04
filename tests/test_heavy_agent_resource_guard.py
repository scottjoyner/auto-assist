from dataclasses import replace
import pytest
from assistx.heavy_agent_resource_guard import Sample,Process,assess,ResourceHold,GIB

P=Process(42,100,0,5)
S=Sample("boot","0000:01:00.0",1_000_000_000,32*GIB,8*GIB,8*GIB,32*GIB,20*GIB,0.,100,200,(P,))
T=replace(S,monotonic_ns=3_000_000_000)
def check(a=S,b=T,**kw):
    args=dict(expected_boot=S.boot,expected_device=S.device,expected_processes=((42,100),),now_ns=T.monotonic_ns)
    args.update(kw)
    return assess(a,b,**args)
def test_clean():
    assert check()["status"]=="preflight_only"
def test_swap_resident_without_paging():
    r=check(b=replace(T,processes=(replace(P,swap_bytes=5*GIB),)))
    assert r["blockers"]==["runtime_swap_resident"]
    assert r["host_swap_in_pages"]==0
def test_host_paging_not_attributed():
    r=check(b=replace(T,swap_in_pages=200))
    assert r["blockers"]==["host_active_swap"]
    assert r["processes"][0]["major_fault_delta"]==0
def test_major_fault_not_necessarily_swap():
    r=check(b=replace(T,processes=(replace(P,major_faults=20),)))
    assert r["status"]=="preflight_only"
    assert r["processes"][0]["major_fault_delta"]==15
@pytest.mark.parametrize("changes",[
    {"boot":"other"},{"device":"0000:02:00.0"},
    {"processes":(replace(P,start_ticks=101),)},{"swap_out_pages":199},
    {"monotonic_ns":1_000_000_001},
])
def test_identity_or_counter_change(changes):
    with pytest.raises(ResourceHold):check(b=replace(T,**changes))
def test_stale():
    with pytest.raises(ResourceHold):check(now_ns=7_000_000_000)
def test_headroom():
    r=check(b=replace(T,available_bytes=1*GIB,swap_free_bytes=0,vram_used_bytes=31*GIB,psi_full_avg10=2.))
    assert set(r["blockers"])=={"ram_headroom_low","vram_headroom_low","swap_headroom_low","memory_pressure"}
def test_swap_disabled_not_low_headroom():
    assert check(b=replace(T,swap_total_bytes=0,swap_free_bytes=0))["status"]=="preflight_only"
