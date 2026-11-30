from __future__ import annotations

import hashlib
import math

import pytest
from pydantic import ValidationError

from assistx.system_one_receipt import (
    DecisionQuestionResult,
    canonical_json_bytes,
    sha256_json,
    validate_decision_receipt,
)


def _choice_question(**overrides):
    question = {
        "name": "route",
        "type": "choice",
        "options": ["chat", "act"],
        "probabilities": [0.9, 0.1],
        "choice": "chat",
        "confidence": 0.9,
        "noul": None,
        "score": None,
    }
    question.update(overrides)
    return question


def _receipt():
    questions = [_choice_question()]
    return {
        "schema": "system-one-decision-receipt-v1",
        "input_sha256": "1" * 64,
        "question_schema_sha256": "2" * 64,
        "candidate_set_sha256": "3" * 64,
        "response_sha256": sha256_json(questions),
        "provider": {
            "provider_id": "my-jev",
            "provider_version": "assistx-agent-policy-v1",
            "model_id": "checkpoint-fixture",
            "model_version": "fixture-v1",
            "model_artifact_sha256": "4" * 64,
            "runtime": {},
        },
        "latency_ms": 1.0,
        "questions": questions,
        "evidence_only": True,
    }


def test_canonical_json_bytes_are_key_order_and_whitespace_invariant():
    first = {"b": 1, "a": {"y": 2, "x": 3}}
    reordered = {"a": {"x": 3, "y": 2}, "b": 1}
    assert canonical_json_bytes(first) == canonical_json_bytes(reordered)
    assert canonical_json_bytes(first) == b'{"a":{"x":3,"y":2},"b":1}\n'
    assert sha256_json(first) == sha256_json(reordered)
    assert sha256_json(first) == hashlib.sha256(
        canonical_json_bytes(first)
    ).hexdigest()


def test_canonical_json_bytes_emit_utf8_not_ascii_escapes():
    raw = canonical_json_bytes({"text": "caf\u00e9"})
    assert "caf\u00e9".encode("utf-8") in raw
    assert b"\\u00e9" not in raw


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
def test_canonical_json_bytes_reject_non_finite_numbers(value):
    with pytest.raises(ValueError):
        canonical_json_bytes({"x": value})
    with pytest.raises(ValueError):
        sha256_json({"x": value})


def test_sha256_json_normalizes_pydantic_models_like_receipt_validation():
    question = DecisionQuestionResult.model_validate(_choice_question())
    assert sha256_json(question) == sha256_json(
        question.model_dump(mode="json")
    )


def test_question_result_enforces_probability_shape_invariants():
    with pytest.raises(ValidationError):
        DecisionQuestionResult.model_validate(
            _choice_question(probabilities=[0.9, 0.2])
        )
    with pytest.raises(ValidationError):
        DecisionQuestionResult.model_validate(
            _choice_question(options=["chat", "chat"])
        )
    with pytest.raises(ValidationError):
        DecisionQuestionResult.model_validate(_choice_question(choice="act"))
    with pytest.raises(ValidationError):
        DecisionQuestionResult.model_validate(
            _choice_question(confidence=0.1)
        )


def test_receipt_hash_fields_enforce_lowercase_64_hex_shape():
    bad_case = _receipt()
    bad_case["input_sha256"] = "A" * 64
    with pytest.raises(ValidationError):
        validate_decision_receipt(bad_case)

    bad_length = _receipt()
    bad_length["candidate_set_sha256"] = "a" * 63
    with pytest.raises(ValidationError):
        validate_decision_receipt(bad_length)

    # A well-formed receipt with the canonical response hash still validates.
    assert validate_decision_receipt(_receipt()).questions[0].choice == "chat"
