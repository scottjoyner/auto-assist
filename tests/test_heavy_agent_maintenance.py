from dataclasses import replace
import hashlib
import pytest
from assistx.heavy_agent_maintenance import Snapshot,prepare,validate_replacement,MaintenanceHold,DROPIN,DROPIN_NAME,GIB
A=Snapshot("lenovo","12345678-1234-1234-1234-123456789abc","fleet-cpu.service",
           "a"*32,42,100,"b"*64,(),"2147483648",1000,500,8*GIB,(42,),True,False,1000)
SHA=hashlib.sha256(DROPIN).hexdigest()
B=replace(A,invocation="c"*32,pid=43,start_ticks=200,dropins=((DROPIN_NAME,SHA),),
          swap_max="0",group_swap_bytes=0,process_swap_bytes=0,group_members=(43,),observed_at_ms=2000)
def test_capsule_is_exact_and_not_authority():
    r=prepare(A,now_ms=1001)
    assert r["dropin_sha256"]==SHA and "MemorySwapMax=0" in r["dropin_text"]
    assert "measured_reload_peak_missing" in r["blockers"] and not r["mutation_authorized"]
def test_stale_and_conflict():
    with pytest.raises(MaintenanceHold):prepare(A,now_ms=32000)
    r=prepare(replace(A,dropins=((DROPIN_NAME,"d"*64),)),now_ms=1001)
    assert "dropin_already_exists" in r["blockers"]
def test_post_restart_requires_exact_change():
    assert validate_replacement(A,B,expected_dropin_sha256=SHA,now_ms=2001)["status"]=="configuration_restored"
    for bad in (replace(B,group_swap_bytes=1),replace(B,fragment_sha256="d"*64),
                replace(B,dropins=()),replace(B,invocation=A.invocation),replace(B,idle=False)):
        assert validate_replacement(A,bad,expected_dropin_sha256=SHA,now_ms=2001)["status"]=="hold"
def test_headroom_is_measured_not_guessed():
    assert "reload_headroom_insufficient" in prepare(A,reload_peak_bytes=7*GIB,now_ms=1001)["blockers"]

def test_writable_configuration_is_maintenance_blocker():
    r=prepare(replace(A,config_group_or_world_writable=True),now_ms=1001)
    assert "unit_configuration_writable_by_others" in r["blockers"]
    assert validate_replacement(A,replace(B,config_group_or_world_writable=True),
        expected_dropin_sha256=SHA,now_ms=2001)["status"]=="hold"
