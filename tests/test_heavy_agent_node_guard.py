from dataclasses import replace
import pytest
from assistx.heavy_agent_node_guard import parse,assess,NodeHold,Process
RAW="""boot 12345678-1234-1234-1234-123456789abc
available 4000000
swap_free 1000000
psi_full 0.00
swap_in 0
swap_out 0
process 10 100 0
"""
A=parse(RAW,observed_ns=1_000_000_000)
B=replace(A,observed_ns=3_000_000_000)
def check(b=B,expected=((10,100),)):
    return assess(A,b,expected=expected,now_ns=3_000_000_000)
def test_clean_owner_pinned_observation():
    assert check()["status"]=="preflight_only"
    assert not check()["admission_granted"]
def test_unknown_inventory_never_dispatches():
    assert "owner_process_inventory_unverified" in check(expected=None)["blockers"]
def test_swap_residency_blocks_despite_free_ram():
    assert "inference_swap_resident" in check(replace(B,processes=(Process(10,100,1),)))["blockers"]
def test_low_ram_and_paging():
    r=check(replace(B,mem_available_kib=860*1024,swap_out=3))
    assert set(r["blockers"])=={"available_ram_below_floor","host_active_swap"}
def test_restarted_process_and_counter_reset():
    r=check(replace(B,processes=(Process(10,101,0),)))
    assert "runtime_identity_changed" in r["blockers"]
@pytest.mark.parametrize("raw",[RAW+"available 1\n",RAW.replace("process 10 100 0\n",""),RAW.replace("0.00","nan")])
def test_invalid_samples(raw):
    with pytest.raises(NodeHold):parse(raw,observed_ns=1)
