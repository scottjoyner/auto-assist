"""Hermetic promotion-gate coverage: only real, finite scores are evidence.

The promotion decision is an input to operator review, so an unscored or
malformed rescore run must fail closed instead of satisfying the score floor.
"""

from types import SimpleNamespace

import pytest

from assistx import harness_gates as hg
from assistx.evaluation_registry import HarnessSuiteDef

CHAIN = SimpleNamespace(chain_id="chain-hermetic")
SUITE = HarnessSuiteDef(id="cpm-tb2-bench-v1", schema_version="test", min_trials=1)


def _run(score, *, status="DONE", chain_id=None, stage="rescore", marked=True):
    return {
        "id": "run",
        "status": status,
        "score": score,
        "metadata": {
            "harness_evolution": marked,
            "chain_id": chain_id or CHAIN.chain_id,
            "stage": stage,
        },
    }


def _dataset():
    return {
        "ref": "datasets/train.jsonl",
        "source_session_ids": ["session-1"],
        "redacted": True,
        "deduplicated": True,
        "held_out_split": True,
    }


def _decide(runs, **kwargs):
    return hg.evaluate_promotion(CHAIN, SUITE, runs, dataset=_dataset(), **kwargs)


def test_boolean_scores_are_not_promotion_evidence():
    decision = _decide([_run(True), _run(False)])

    assert decision.promote is False
    assert decision.checks["trials_met"] is False
    assert decision.checks["runs_ok"] is False
    assert decision.checks["score_floor"] is False
    assert any("incomplete or unscored" in r for r in decision.reasons)
    assert any("below floor" in r for r in decision.reasons)


@pytest.mark.parametrize("score", ["0.99", None, object(), {"value": 1.0}])
def test_non_numeric_scores_fail_closed(score):
    decision = _decide([_run(score)])

    assert decision.promote is False
    assert decision.checks["trials_met"] is False
    assert decision.checks["runs_ok"] is False


@pytest.mark.parametrize("score", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_scores_fail_closed(score):
    decision = _decide([_run(score)])

    assert decision.promote is False
    assert decision.checks["trials_met"] is False
    assert decision.checks["runs_ok"] is False
    assert decision.checks["score_floor"] is False


def test_finite_numeric_scores_still_promote():
    decision = _decide([_run(1.0), _run(0.85)], incumbent_score=0.8)

    assert decision.promote is True
    assert decision.reasons == []
    assert all(decision.checks.values())


def test_integer_scores_are_valid_evidence():
    decision = _decide([_run(1)])

    assert decision.checks["trials_met"] is True
    assert decision.promote is True


def test_dataset_trace_gate_rejects_each_missing_provenance_field():
    expected = {
        "ref": "ref",
        "source_session_ids": "session ids",
        "redacted": "redacted",
        "deduplicated": "deduplicated",
        "held_out_split": "held-out split",
    }
    for field, fragment in expected.items():
        dataset = _dataset()
        del dataset[field]
        ok, failures = hg.dataset_trace_gate(dataset)
        assert ok is False
        assert len(failures) == 1
        assert fragment in " ".join(failures).lower()

    ok, failures = hg.dataset_trace_gate(None)
    assert (ok, failures) == (False, ["no dataset provenance recorded"])
