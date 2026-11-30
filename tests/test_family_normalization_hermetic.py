"""Hermetic coverage for the pure task-family normalization helper.

``assistx.benchmark_allocation_policy.normalize_family`` canonicalizes a task's
family label (including aliases and JSON-encoded payloads) into the closed set
of benchmark families. It performs no I/O, so these tests use only plain dicts.
"""
from __future__ import annotations

from copy import deepcopy

import pytest

from assistx.benchmark_allocation_policy import normalize_family


@pytest.mark.parametrize(
    ("task", "expected"),
    [
        ({"kind": "CODE_REVIEW"}, "coding"),
        ({"task_family": "Research"}, "reasoning"),
        ({"task_family": "tool-use"}, "tool_use"),
        ({"task_family": "  summarize  "}, "summarization"),
        ({"task_family": "compress"}, "compression"),
        ({"task_family": "extract"}, "extraction"),
        ({"task_family": "Context"}, "long_context"),
        ({"task_family": "already_canonical"}, "already_canonical"),
    ],
)
def test_aliases_and_formatting_are_normalized(
    task: dict[str, object], expected: str
) -> None:
    assert normalize_family(task) == expected


def test_payload_family_wins_over_workload_class_and_top_level_fields() -> None:
    task = {
        "task_family": "coding",
        "kind": "summarization",
        "payload": {"workload_class": "research", "task_family": "Tool Use"},
    }

    assert normalize_family(task) == "tool_use"


def test_json_encoded_payload_is_parsed_without_mutating_input() -> None:
    task = {"payload_json": '{"task_family": "code"}', "kind": "reasoning"}
    before = deepcopy(task)

    assert normalize_family(task) == "coding"
    assert task == before


def test_missing_family_falls_back_to_general() -> None:
    assert normalize_family({}) == "general"
    assert normalize_family({"payload": {}}) == "general"
    assert normalize_family({"payload_json": "not json"}) == "general"


@pytest.mark.parametrize("value", [None, "coding", 17, ["coding"]])
def test_non_mapping_task_fails_closed_to_general(value: object) -> None:
    assert normalize_family(value) == "general"  # type: ignore[arg-type]
