import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "bonsai_canary_fixture", Path(__file__).resolve().parents[1] / "scripts" / "qualify-bonsai-context-canary.py"
)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


def report():
    return {
        "status": "PASS",
        "model": m.EXPECTED_MODEL,
        "slots": 2,
        "context_per_slot": 16384,
        "peak_observed_busy_slots": 2,
        "slot_observation_samples": 8,
        "parallel_log_slot_ids": [0, 1],
        "parallel_log_task_count": 3,
        "observer_errors": ["TimeoutError"],
        "warmup_pass": True,
        "structured_passes": 2,
        "long_context_tokens": 15045,
        "long_context_cached_tokens": 0,
        "long_context_pass": True,
        "swap_before_after_kib": 0,
        "systemd_swap_limit": 0,
        "production_admission": False,
    }


def test_two_slots_long_context_and_no_swap_qualify():
    assert m.qualifies(report())


@pytest.mark.parametrize(
    "change",
    [
        {"peak_observed_busy_slots": 1},
        {"parallel_log_slot_ids": [0]},
        {"parallel_log_task_count": 1},
        {"slot_observation_samples": 4},
        {"structured_passes": 1},
        {"long_context_pass": False},
        {"long_context_tokens": 11999},
        {"swap_before_after_kib": 1},
        {"systemd_swap_limit": None},
        {"observer_errors": ["ConnectionError"]},
    ],
)
def test_any_material_qualification_failure_holds(change):
    assert not m.qualifies({**report(), **change})
