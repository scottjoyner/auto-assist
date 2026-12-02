from dataclasses import replace
import pytest
from assistx.heavy_agent_capacity import Profile, select_profiles

BASE = Profile("ornith-64k-2", "ornith", 262144, 65536, 2, 28*2**30,
               99, 100, 8.0, 30.0, True, True, True)
def pick(profiles, **overrides):
    return select_profiles(profiles, **dict(dict(prompt_tokens=60000, output_tokens=4096,
        parallel_jobs=2, vram_bytes=32*2**30, reserve_bytes=2*2**30), **overrides))

def test_ranks_successful_tasks_not_raw_token_rate():
    faster = replace(BASE, profile_id="inkling-64k-2", model="inkling",
                     successful_tasks_per_minute=10.0)
    assert pick([BASE, faster]) == [faster, BASE]

@pytest.mark.parametrize("change", [
    {"measured_context_per_slot": 32000}, {"measured_slots": 1},
    {"measured_peak_vram_bytes": 31*2**30}, {"task_passes": 94},
    {"full_gpu": False}, {"context_verified": False}, {"tool_contract_verified": False},
    {"successful_tasks_per_minute": float("nan")}, {"task_total": 0},
    {"measured_context_per_slot": 524288}, {"p95_seconds": float("inf")},
])
def test_rejects_unqualified_profiles(change):
    assert pick([replace(BASE, **change)]) == []

def test_output_reservation_counts():
    assert pick([BASE], prompt_tokens=64000, output_tokens=4096) == []

def test_duplicate_identity_rejected():
    with pytest.raises(ValueError):
        pick([BASE, BASE])
