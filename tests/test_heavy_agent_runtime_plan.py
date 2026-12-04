from dataclasses import replace
import pytest
from assistx.heavy_agent_runtime_plan import Candidate,Runtime,Host,plan,GIB,MIB
O=Candidate("ornith","qwen35moe",22*GIB,262144)
I=Candidate("inkling","inkling2_loop",16*GIB,1048576)
R=Runtime("rocm",frozenset({"qwen35moe"}),32*GIB,32*GIB,True,True)
H=Host(32*GIB,0,48*GIB,2*GIB,0.0,False)
def test_profile_targets_not_admission():
    result=plan(O,R,H)
    assert result["status"]=="preflight_only" and not result["execution_authorized"]
    assert max(p["context_per_slot"] for p in result["profiles"])==262144
    assert all(p["qualification"]=="not_measured" for p in result["profiles"])
def test_inkling_requires_runtime_marker():
    assert "architecture_marker_absent" in plan(I,R,H)["blockers"]
    v=replace(R,architecture_markers=frozenset({"inkling2_loop"}))
    assert max(p["context_per_slot"] for p in plan(I,v,H)["profiles"])==1048576
def test_observed_pressure_and_memory_disagreement():
    h=replace(H,vram_used_bytes=7*GIB,swap_free_bytes=2*MIB,active_model=True)
    r=replace(R,device_free_bytes=1286*MIB)
    result=plan(O,r,h)
    assert set(result["blockers"])=={"device_free_memory_disagreement",
        "weights_and_reserve_do_not_fit","swap_headroom_low","shared_gpu_requires_owner_window"}
def test_no_negative_free_memory():
    with pytest.raises(ValueError):
        plan(O,R,replace(H,vram_used_bytes=33*GIB))
def test_device_mismatch_and_pressure():
    r=replace(R,device_total_bytes=16*GIB,device_free_bytes=16*GIB)
    h=replace(H,memory_psi_avg10=2.0)
    assert {"device_capacity_mismatch","host_memory_pressure"}<=set(plan(O,r,h)["blockers"])
