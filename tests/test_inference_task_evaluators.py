"""Pure, offline contract tests for inference task evaluator specs.

No model, network, Neo4j or subprocess is used: these helpers only shape and
validate in-memory dictionaries and parse JSON text.
"""

from __future__ import annotations

import pytest

from assistx.inference_task_evaluators import (
    parse_json_object,
    validate_task_evaluator_spec,
)


def test_validate_rejects_non_object_and_unknown_kind():
    with pytest.raises(ValueError, match="must be an object"):
        validate_task_evaluator_spec(["structured_json"])
    with pytest.raises(ValueError, match="must be one of"):
        validate_task_evaluator_spec({"kind": "unknown"})


def test_validate_strips_kind_and_keeps_unknown_fields():
    spec = validate_task_evaluator_spec(
        {
            "kind": "  structured_json  ",
            "required_keys": ["a"],
            "owner_note": "opaque",
        }
    )
    assert spec["kind"] == "structured_json"
    assert spec["owner_note"] == "opaque"


def test_structured_json_shape_and_rejections():
    spec = validate_task_evaluator_spec(
        {
            "kind": "structured_json",
            "required_keys": ["a", "b"],
            "exact_values": {"a": 1},
            "allowed_keys": ["a", "b"],
        }
    )
    assert spec["exact_values"] == {"a": 1}
    assert spec["allowed_keys"] == ["a", "b"]
    with pytest.raises(ValueError, match="required_keys.*must be a list"):
        validate_task_evaluator_spec({"kind": "structured_json"})
    with pytest.raises(ValueError, match="exact_values must be an object"):
        validate_task_evaluator_spec(
            {
                "kind": "structured_json",
                "required_keys": [],
                "exact_values": [],
            }
        )
    with pytest.raises(ValueError, match="allowed_keys must be a list"):
        validate_task_evaluator_spec(
            {
                "kind": "structured_json",
                "required_keys": [],
                "allowed_keys": {},
            }
        )


def test_review_findings_normalizes_thresholds_and_rejects_bad_ids():
    spec = validate_task_evaluator_spec(
        {
            "kind": "review_findings",
            "expected_ids": ["x", "y"],
            "min_recall": 0,
            "min_precision": 1,
        }
    )
    assert spec["min_recall"] == 0.0
    assert spec["min_precision"] == 1.0
    with pytest.raises(ValueError, match="expected_ids cannot be empty"):
        validate_task_evaluator_spec({"kind": "review_findings", "expected_ids": []})
    with pytest.raises(ValueError, match="expected_ids must be unique"):
        validate_task_evaluator_spec(
            {
                "kind": "review_findings",
                "expected_ids": ["x", "x"],
            }
        )
    with pytest.raises(ValueError, match="thresholds must be 0..1"):
        validate_task_evaluator_spec(
            {
                "kind": "review_findings",
                "expected_ids": ["x"],
                "min_recall": 1.5,
            }
        )


def test_constraint_retention_requires_nonempty_terms():
    spec = validate_task_evaluator_spec(
        {
            "kind": "constraint_retention",
            "required_exact_terms": ["keep"],
            "forbidden_terms": ["drop"],
        }
    )
    assert spec["required_exact_terms"] == ["keep"]
    with pytest.raises(ValueError, match="required_exact_terms cannot be empty"):
        validate_task_evaluator_spec(
            {
                "kind": "constraint_retention",
                "required_exact_terms": [],
            }
        )
    with pytest.raises(ValueError, match="forbidden_terms must be a list"):
        validate_task_evaluator_spec(
            {
                "kind": "constraint_retention",
                "required_exact_terms": ["keep"],
                "forbidden_terms": "drop",
            }
        )


def test_python_function_normalizes_tests_without_executing_them():
    raw = {
        "kind": "python_function",
        "function_name": " score ",
        "tests": [{"args": [1], "kwargs": {"b": 2}, "expected": 3, "extra": "ignored"}],
        "timeout_seconds": 1,
    }
    spec = validate_task_evaluator_spec(raw)
    assert spec["function_name"] == "score"
    assert spec["timeout_seconds"] == 1.0
    assert spec["tests"] == [
        {"args": [1], "kwargs": {"b": 2}, "expected": 3},
    ]
    # The top-level spec is a new object; nested args/kwargs are reused as-is.
    assert spec is not raw


def test_python_function_rejects_bad_identifiers_tests_and_timeout():
    with pytest.raises(ValueError, match="function_name must be a valid identifier"):
        validate_task_evaluator_spec(
            {
                "kind": "python_function",
                "function_name": "not-an-id",
                "tests": [{"expected": 1}],
            }
        )
    with pytest.raises(ValueError, match="tests must be a non-empty list"):
        validate_task_evaluator_spec(
            {
                "kind": "python_function",
                "function_name": "f",
                "tests": [],
            }
        )
    with pytest.raises(ValueError, match=r"tests\[0\].expected is required"):
        validate_task_evaluator_spec(
            {
                "kind": "python_function",
                "function_name": "f",
                "tests": [{}],
            }
        )
    with pytest.raises(ValueError, match=r"tests\[0\].args must be a list"):
        validate_task_evaluator_spec(
            {
                "kind": "python_function",
                "function_name": "f",
                "tests": [{"args": {}, "expected": 1}],
            }
        )
    with pytest.raises(ValueError, match="timeout_seconds must be between"):
        validate_task_evaluator_spec(
            {
                "kind": "python_function",
                "function_name": "f",
                "tests": [{"expected": 1}],
                "timeout_seconds": 9.0,
            }
        )


def test_parse_json_object_plain_and_fenced():
    assert parse_json_object('{"a": 1}') == ({"a": 1}, None)
    assert parse_json_object('```json\n{"a": 1}\n```') == ({"a": 1}, None)


def test_parse_json_object_rejects_non_object_and_invalid_json():
    assert parse_json_object("[1, 2]") == ({}, "expected a JSON object")
    parsed, error = parse_json_object("{not json}")
    assert parsed == {}
    assert error is not None and error.startswith("invalid JSON:")
