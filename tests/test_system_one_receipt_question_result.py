"""Hermetic contract tests for System-One decision-question result validation.

These exercise the pure pydantic validators in ``system_one_receipt`` directly,
using in-memory dict fixtures only: no network, database, receipt-envelope hash
or live provider is involved. The sibling ``test_system_one_receipt.py`` covers
end-to-end shadow binding with a single valid ``choice`` fixture; the cases here
pin the per-question rules for all three result types and their negative edges,
which had no direct coverage.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from assistx.system_one_receipt import DecisionQuestionResult


def _choice(**overrides):
    question = {
        "name": "route",
        "type": "choice",
        "options": ["chat", "act"],
        "probabilities": [0.9, 0.1],
        "choice": "chat",
    }
    question.update(overrides)
    return question


@pytest.mark.parametrize(
    "overrides",
    [
        {},
        {"confidence": 0.9},
        {"probabilities": [0.5, 0.5], "choice": "act"},  # tied maximum is allowed
        {"probabilities": [0.0, 1.0], "choice": "act"},  # boundary probabilities
    ],
)
def test_valid_choice_question_results(overrides):
    result = DecisionQuestionResult.model_validate(_choice(**overrides))

    assert result.type == "choice"
    assert result.choice in result.options
    assert result.noul is None
    assert result.score is None


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"options": ["chat", "chat"]}, "options must be unique"),
        ({"options": ["chat", ""]}, "options must be non-empty"),
        ({"probabilities": [1.2, -0.2]}, "probabilities must be finite values"),
        ({"probabilities": [float("nan"), 1.0]}, "probabilities must be finite values"),
        ({"probabilities": [0.8, 0.1]}, "probabilities must sum to 1"),
        ({"probabilities": [0.5, 0.3, 0.2]}, "cardinality mismatch"),
        ({"choice": "other"}, "choice must be one of the supplied options"),
        ({"choice": "act"}, "choice must correspond to a maximum-probability option"),
        ({"confidence": 0.5}, "confidence must match selected option probability"),
        ({"noul": 0.9}, "choice result cannot carry noul/score"),
        ({"score": 1.0}, "choice result cannot carry noul/score"),
    ],
)
def test_invalid_choice_question_results_fail_closed(overrides, message):
    with pytest.raises(ValidationError, match=message):
        DecisionQuestionResult.model_validate(_choice(**overrides))


def _noul(**overrides):
    question = {
        "name": "confirm",
        "type": "noul",
        "options": ["false", "true"],
        "probabilities": [0.2, 0.8],
        "choice": "true",
        "noul": 0.8,
    }
    question.update(overrides)
    return question


def test_valid_noul_question_result():
    result = DecisionQuestionResult.model_validate(_noul())

    assert result.type == "noul"
    assert result.noul == 0.8
    assert result.score is None


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        (
            {"options": ["no", "yes"], "choice": "yes"},
            "noul receipt options must be false/true",
        ),
        ({"noul": None}, "noul result requires the true probability"),
        ({"noul": 0.2}, r"noul must match P\(true\)"),
        ({"score": 1.0}, "noul result cannot carry a score"),
    ],
)
def test_invalid_noul_question_results_fail_closed(overrides, message):
    with pytest.raises(ValidationError, match=message):
        DecisionQuestionResult.model_validate(_noul(**overrides))


def _score(**overrides):
    question = {
        "name": "rank",
        "type": "score",
        "options": ["a", "b"],
        "probabilities": [0.7, 0.3],
        "choice": "a",
        "score": 2.5,
    }
    question.update(overrides)
    return question


def test_valid_score_question_result():
    result = DecisionQuestionResult.model_validate(_score())

    assert result.type == "score"
    assert result.score == 2.5
    assert result.noul is None


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"score": None}, "score result requires a finite score"),
        ({"score": float("inf")}, "score result requires a finite score"),
        ({"noul": 0.7}, "score result cannot carry noul"),
    ],
)
def test_invalid_score_question_results_fail_closed(overrides, message):
    with pytest.raises(ValidationError, match=message):
        DecisionQuestionResult.model_validate(_score(**overrides))
