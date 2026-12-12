"""Hermetic contract coverage for the pure quality-gated scoring predicate.

``_policy_score`` maps a single in-memory counterfactual row to an inverse-latency
score. It reads no services, DB, env vars or module state, so these cases need no
fixtures beyond plain dicts. This pins the rejection branches that keep an
unaccepted or malformed observation out of the reported quality score.
"""

import pytest

from assistx.inference_policy_experiment import _policy_score


@pytest.mark.parametrize("row", [
    None,
    {},
    {"acceptance_passed": None, "wall_ms": 100},
    {"acceptance_passed": True, "wall_ms": None},
    {"acceptance_passed": True, "wall_ms": "100"},
])
def test_policy_score_returns_none_for_missing_or_invalid_inputs(row):
    # No acceptance verdict and no numeric wall time means "no score", not zero.
    assert _policy_score(row) is None


@pytest.mark.parametrize("accepted", [False, 1, "yes"])
def test_policy_score_requires_the_true_boolean_verdict(accepted):
    # Identity check (``is not True``): truthy non-bool verdicts score zero.
    assert _policy_score({"acceptance_passed": accepted, "wall_ms": 100}) == 0.0


@pytest.mark.parametrize("wall_ms", [0, -5.0])
def test_policy_score_rejects_non_positive_latency(wall_ms):
    assert _policy_score({"acceptance_passed": True, "wall_ms": wall_ms}) == 0.0


@pytest.mark.parametrize("wall_ms,expected", [
    (100, 10.0),
    (3, 333.33333333),
    (1500, 0.66666667),
])
def test_policy_score_is_rounded_inverse_latency(wall_ms, expected):
    assert _policy_score({"acceptance_passed": True, "wall_ms": wall_ms}) == expected


def test_policy_score_bool_latency_is_pinned_not_endorsed():
    # bool is an int subclass, so wall_ms=True passes isinstance and becomes 1.0.
    # Pin the observed behaviour; it is not an endorsement of bool as latency.
    assert _policy_score({"acceptance_passed": True, "wall_ms": True}) == 1000.0
