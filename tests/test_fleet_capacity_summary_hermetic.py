"""Hermetic coverage for the fleet capacity/status summary helper.

``build_capacity_forecast`` in ``assistx.capacity_forecast`` is a pure helper:
it reduces in-memory task, node and value-matrix snapshots into the summary,
bottlenecks and admission policy surfaced on the fleet dashboard. Its two
small guards (``_finite_int`` and ``_finite_rate``) decide whether malformed
telemetry is usable evidence. No network, database or LLM is involved.
"""
from __future__ import annotations

import math

import pytest

from assistx.capacity_forecast import (
    _finite_int,
    _finite_rate,
    build_capacity_forecast,
)


@pytest.mark.parametrize(
    "value,expected",
    [
        (7, 7),
        (-2, -2),
        (3.0, 3),
        (True, None),
        (False, None),
        (2.5, None),
        (float("nan"), None),
        (float("inf"), None),
        ("12", None),
        (None, None),
        ([], None),
    ],
)
def test_finite_int_only_accepts_finite_integral_non_booleans(value, expected) -> None:
    assert _finite_int(value) == expected


@pytest.mark.parametrize(
    "value,expected",
    [(20, 20.0), (12.5, 12.5), ("22.5", 22.5), (" 9 ", 9.0)],
)
def test_finite_rate_accepts_positive_finite_readings(value, expected) -> None:
    assert _finite_rate(value) == expected


@pytest.mark.parametrize(
    "value", [True, False, 0, -1, float("nan"), float("inf"), "n/a", "", None, [], {}]
)
def test_finite_rate_rejects_unusable_readings(value) -> None:
    assert _finite_rate(value) is None


def test_unusable_node_capacity_falls_back_without_crashing() -> None:
    nodes = [
        {"online": True, "max_concurrent": "six", "weight": 3},
        {"service_ok": True, "max_concurrent": True, "weight": "bad"},
        {"online": True, "max_concurrent": 2.5, "weight": 4},
        {"online": True, "max_concurrent": 0},
        {"online": True, "max_concurrent": float("nan")},
        {"online": False, "max_concurrent": 100},
    ]

    summary = build_capacity_forecast([], nodes, {})["summary"]

    assert summary["online_capacity"] == 10  # 3 + 1 + 4 + 1 + 1, offline ignored
    assert summary["available_slots"] == 10
    assert summary["ready"] == 0
    assert summary["running"] == 0


def test_unusable_tps_rows_are_ignored_and_surface_a_bottleneck() -> None:
    bad_readings = ["not-a-number", float("nan"), float("inf"), True, -5, None]
    entries = [
        {"loaded": True, "online": True, "tokens_per_second": value}
        for value in bad_readings
    ]
    entries.append({"loaded": True, "online": False, "tokens_per_second": 100})

    result = build_capacity_forecast(
        [{"id": "r", "status": "READY", "kind": "coding"}],
        [{"online": True, "max_concurrent": 2}],
        {"entries": entries},
    )

    assert result["summary"]["aggregate_loaded_tps"] == 0.0
    assert result["summary"]["estimated_tasks_per_hour"] == 0.0
    assert result["summary"]["estimated_queue_hours"] is None
    assert "no measured TPS for loaded online models" in result["bottlenecks"]


def test_numeric_string_tps_and_target_tokens_are_honoured() -> None:
    result = build_capacity_forecast(
        [{"id": "r", "status": "READY", "kind": "coding"}],
        [{"online": True, "max_concurrent": 2}],
        {"entries": [{"loaded": True, "online": True, "tokens_per_second": "22.5"}]},
        target_tokens=1024,
    )

    assert result["summary"]["aggregate_loaded_tps"] == 22.5
    assert result["summary"]["estimated_tasks_per_hour"] == round(22.5 * 3600 / 1024, 2)
    assert result["summary"]["estimated_queue_hours"] > 0
    assert "no measured TPS for loaded online models" not in result["bottlenecks"]


def test_unusable_target_tokens_falls_back_without_crashing() -> None:
    result = build_capacity_forecast(
        [],
        [],
        {"entries": [{"loaded": True, "online": True, "tokens_per_second": 10}]},
        target_tokens="bad",
    )

    assert result["summary"]["estimated_tasks_per_hour"] == round(10 * 3600 / 1, 2)
    assert math.isfinite(result["summary"]["estimated_tasks_per_hour"])


def test_bad_created_at_ts_does_not_break_preemption_ordering() -> None:
    ready = [{"id": f"u{idx}", "status": "READY"} for idx in range(3)]

    def running(task_id, created_at_ts):
        return {
            "id": task_id,
            "status": "RUNNING",
            "payload": {"queue_class": "batch"},
            "claimed_by": "n1",
            "created_at_ts": created_at_ts,
        }

    result = build_capacity_forecast(
        ready + [
            running("a", "bad"),
            running("b", 100),
            running("c", 2.5),
            running("d", 200),
        ],
        [{"online": True, "max_concurrent": 1}],
        {},
    )

    # Unusable timestamps sort as 0; the rest keep their numeric ordering.
    assert [row["task_id"] for row in result["preemption_plan"]] == ["d", "b", "a"]
    assert all(row["executable"] is False for row in result["preemption_plan"])
    assert result["summary"]["available_slots"] == 0
