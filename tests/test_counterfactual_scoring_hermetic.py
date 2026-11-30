from __future__ import annotations

import math

import pytest

from assistx.inference_policy_experiment import (
    DEFAULT_AUTHORITY,
    _policy_score,
    summarize_counterfactuals,
)


def _row(
    policy_id: str,
    wall_ms: object,
    *,
    case_id: str = "case-1",
    success: bool = True,
    accepted: bool = True,
    telemetry: dict[str, object] | None = None,
) -> dict[str, object]:
    row: dict[str, object] = {
        "case_id": case_id,
        "policy_id": policy_id,
        "success": success,
        "acceptance_passed": accepted,
        "wall_ms": wall_ms,
    }
    if telemetry is not None:
        row.update(telemetry)
    return row


def test_policy_score_is_quality_gated_inverse_latency() -> None:
    assert _policy_score({"acceptance_passed": True, "wall_ms": 200}) == 5.0
    assert _policy_score({"acceptance_passed": True, "wall_ms": 250}) == 4.0


def test_policy_score_missing_evidence_returns_none() -> None:
    assert _policy_score(None) is None
    assert _policy_score({"wall_ms": 200}) is None
    assert _policy_score({"acceptance_passed": True, "wall_ms": "200"}) is None


def test_policy_score_zero_when_acceptance_failed() -> None:
    assert _policy_score({"acceptance_passed": False, "wall_ms": 100}) == 0.0


@pytest.mark.parametrize(
    "wall_ms",
    [True, False, 0, -5, math.nan, math.inf, -math.inf],
    ids=["bool_true", "bool_false", "zero", "negative", "nan", "inf", "neg_inf"],
)
def test_policy_score_fails_closed_on_unusable_wall_ms(wall_ms: object) -> None:
    assert _policy_score({"acceptance_passed": True, "wall_ms": wall_ms}) == 0.0


def test_counterfactuals_pick_fastest_eligible_and_report_speedup() -> None:
    summary = summarize_counterfactuals(
        [_row("base", 200), _row("fast", 100), _row("slow", 400)],
        baseline_policy_id="base",
    )
    assert summary["schema"] == "assistx-inference-policy-counterfactual-v1"
    assert summary["case_count"] == 1
    case = summary["cases"][0]
    assert case["eligible_policy_count"] == 3
    assert case["best_observed_policy_id"] == "fast"
    assert case["best_observed_wall_ms"] == 100
    assert case["best_observed_policy_score"] == 10.0
    assert case["selected_policy_score"] == 5.0
    assert case["baseline_wall_ms"] == 200
    assert case["baseline_to_best_speedup"] == 2.0
    assert case["routing_authority_changed"] is False
    assert summary["authority"] == DEFAULT_AUTHORITY
    assert "No result is promoted" in summary["note"]


def test_counterfactuals_exclude_ineligible_rows() -> None:
    summary = summarize_counterfactuals(
        [
            _row("ok", 100),
            _row("failed", 50, success=False),
            _row("rejected", 60, accepted=False),
            _row("telemetry", 70, telemetry={"telemetry_required": True, "telemetry_valid": False}),
        ]
    )
    case = summary["cases"][0]
    assert case["eligible_policy_count"] == 1
    assert case["best_observed_policy_id"] == "ok"
    assert case["best_observed_policy_score"] == 10.0


def test_counterfactuals_no_eligible_rows_fails_closed() -> None:
    summary = summarize_counterfactuals(
        [_row("bool", True), _row("nan", math.nan), _row("zero", 0)],
        baseline_policy_id="bool",
    )
    case = summary["cases"][0]
    assert case["eligible_policy_count"] == 0
    assert case["best_observed_policy_id"] is None
    assert case["best_observed_policy_score"] is None
    assert case["selected_policy_score"] == 0.0
    assert case["baseline_to_best_speedup"] is None


def test_counterfactuals_nonfinite_rows_never_become_best() -> None:
    summary = summarize_counterfactuals(
        [_row("nan", math.nan), _row("inf", math.inf), _row("good", 100)]
    )
    case = summary["cases"][0]
    assert case["eligible_policy_count"] == 1
    assert case["best_observed_policy_id"] == "good"


@pytest.mark.parametrize(
    "baseline_wall_ms,baseline_id",
    [(True, "bad_base"), (0, "bad_base"), (100, "missing")],
    ids=["bool_baseline", "zero_baseline", "missing_baseline"],
)
def test_counterfactuals_unusable_baseline_yields_no_speedup(
    baseline_wall_ms: object, baseline_id: str
) -> None:
    summary = summarize_counterfactuals(
        [_row("fast", 100), _row("bad_base", baseline_wall_ms)],
        baseline_policy_id=baseline_id,
    )
    case = summary["cases"][0]
    assert case["best_observed_policy_id"] == "fast"
    assert case["baseline_to_best_speedup"] is None


def test_counterfactuals_empty_results() -> None:
    summary = summarize_counterfactuals([])
    assert summary["case_count"] == 0
    assert summary["cases"] == []
    assert summary["authority"] == DEFAULT_AUTHORITY


def test_counterfactuals_group_by_case_id_sorted() -> None:
    summary = summarize_counterfactuals(
        [
            _row("b", 200, case_id="case-b"),
            _row("a", 100, case_id="case-a"),
            _row("n", 300, case_id=""),
        ]
    )
    assert [case["case_id"] for case in summary["cases"]] == [
        "",
        "case-a",
        "case-b",
    ]
