from dataclasses import replace
import pytest
from assistx.heavy_agent_service_recovery import Runtime,plan,GIB,RecoveryHold

R=Runtime(42,100,1234,"model","/user.slice/fleet-cpu.service",GIB//4,GIB//4,
          GIB,"max",42,(42,),True)
def row(r=R,available=8*GIB):
    return plan("node",available,[r])["runtimes"][0]
def test_review_candidate_never_authorized():
    r=row()
    assert r["action"]=="owner_review_rolling_restart_candidate"
    assert not r["mutation_authorized"] and not r["blockers"]
def test_shared_scope_or_wrong_service_owner_held():
    for r in (replace(R,cgroup="/session.scope"),replace(R,main_pid=43),replace(R,group_members=(42,43))):
        assert "exclusive_service_custody_unverified" in row(r)["blockers"]
def test_low_memory_or_busy_held():
    assert "conservative_restart_headroom_insufficient" in row(available=GIB)["blockers"]
    assert "endpoint_idle_unverified" in row(replace(R,idle=None))["blockers"]
    assert "endpoint_idle_unverified" in row(replace(R,idle=False))["blockers"]
def test_zero_swap_does_not_request_restart():
    assert row(replace(R,swap_bytes=0,group_swap_bytes=0))["action"]=="no_residency_recovery_needed"
def test_duplicate_identity_rejected():
    with pytest.raises(RecoveryHold):plan("node",8*GIB,[R,R])
