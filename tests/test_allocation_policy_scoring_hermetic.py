"""Hermetic coverage for allocation-policy benchmark evidence scoring.

``assistx.benchmark_allocation_policy._family_value_matrix`` maps a stored
per-family profile onto value-matrix rows used by the allocation planner. It is
a pure dict-to-dict helper: these tests use only plain dicts and never touch a
Neo4j factory, network, or LLM.
"""

from __future__ import annotations

from copy import deepcopy

import pytest

from assistx.benchmark_allocation_policy import _family_value_matrix, _finite_score


@pytest.mark.parametrize(
    "value",
    [True, False, None, float("nan"), float("inf"), float("-inf"), "not-a-number", [], {}],
)
def test_finite_score_rejects_unusable_evidence(value: object) -> None:
    assert _finite_score(value) == 0.0


@pytest.mark.parametrize(
    ("value", "expected"),
    [(0, 0.0), (7, 7.0), (0.25, 0.25), ("0.75", 0.75), (" 3 ", 3.0), (-1, -1.0)],
)
def test_finite_score_accepts_finite_numeric_evidence(value: object, expected: float) -> None:
    assert _finite_score(value) == expected


def _matrix() -> dict:
    return {
        "entries": [
            {
                "node_id": "optiplex",
                "model_id": "small-summary",
                "quality_score": 0.9,
                "tokens_per_second": 99.0,
            }
        ]
    }


def _profiles(**fields: object) -> dict:
    return {("optiplex", "small-summary", "summarization"): fields}


def test_unusable_scores_fail_closed_instead_of_raising_or_poisoning_ranking() -> None:
    matrix = _matrix()
    profiles = _profiles(
        quality_floor_passed=True,
        quality_score=True,
        quality_confidence=float("nan"),
        reliability="not-a-number",
        tokens_per_second=float("inf"),
        utility_score=["bogus"],
    )

    row = _family_value_matrix(matrix, profiles, "summarization")["entries"][0]

    assert row["benchmark_profile_present"] is True
    assert row["benchmark_quality_floor_passed"] is True
    assert row["quality_score"] == 0.0
    assert row["confidence"] == 0.0
    assert row["success_rate"] == 0.0
    assert row["tokens_per_second"] == 0.0
    assert row["routing_utility_score"] == 0.0


def test_valid_evidence_is_projected_without_mutating_inputs() -> None:
    matrix = _matrix()
    profiles = _profiles(
        quality_floor_passed=True,
        quality_score="0.8",
        quality_confidence=0.6,
        reliability=0.95,
        tokens_per_second="12.5",
        utility_score=7,
    )
    matrix_before = deepcopy(matrix)
    profiles_before = deepcopy(profiles)

    row = _family_value_matrix(matrix, profiles, "summarization")["entries"][0]

    assert row["quality_score"] == 0.8
    assert row["confidence"] == 0.6
    assert row["success_rate"] == 0.95
    assert row["tokens_per_second"] == 12.5
    assert row["routing_utility_score"] == 7.0
    assert matrix == matrix_before
    assert profiles == profiles_before


@pytest.mark.parametrize("passed", ["false", 1, 0.0, None, "true"])
def test_only_literal_true_passes_the_quality_floor(passed: object) -> None:
    profiles = _profiles(
        quality_floor_passed=passed,
        quality_score=0.9,
        reliability=0.9,
        utility_score=0.9,
    )

    row = _family_value_matrix(_matrix(), profiles, "summarization")["entries"][0]

    assert row["benchmark_quality_floor_passed"] is False
    assert row["quality_score"] == 0.0
    assert row["success_rate"] == 0.0
    assert row["routing_utility_score"] == 0.0


def test_missing_profile_does_not_fabricate_a_floor_result() -> None:
    row = _family_value_matrix(_matrix(), {}, "summarization")["entries"][0]

    assert row["benchmark_task_family"] == "summarization"
    assert row["benchmark_profile_present"] is False
    assert "benchmark_quality_floor_passed" not in row
    assert row["quality_score"] == 0.9
