"""Offline, in-memory contract pins for benchmark task-family normalization.

``normalize_family`` is the pure entry point that decides which task family the
benchmark allocation planner uses for a task. It has no DB/network/filesystem
dependency; these cases exercise only dict/JSON-string fixtures.
"""

from __future__ import annotations

import pytest

from assistx.benchmark_allocation_policy import normalize_family


def test_payload_task_family_has_highest_precedence():
    task = {
        "payload": {"task_family": "Code-Review", "workload_class": "extraction"},
        "task_family": "summarization",
        "kind": "compression",
    }
    assert normalize_family(task) == "coding"


def test_payload_workload_class_precedes_top_level_fields():
    task = {
        "payload": {"workload_class": "Tools"},
        "task_family": "coding",
        "kind": "extraction",
    }
    assert normalize_family(task) == "tool_use"


def test_top_level_task_family_precedes_kind():
    assert normalize_family({"task_family": "Long Context", "kind": "coding"}) == "long_context"


def test_kind_is_used_when_no_family_field_is_present():
    assert normalize_family({"kind": "SUMMARIZE"}) == "summarization"


def test_empty_task_and_falsy_family_fields_default_to_general():
    assert normalize_family({}) == "general"
    assert normalize_family({"task_family": "", "kind": None}) == "general"


def test_empty_string_family_falls_through_to_next_source():
    task = {
        "payload": {"task_family": "", "workload_class": "compress"},
        "task_family": "coding",
    }
    assert normalize_family(task) == "compression"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("  Code-Review  ", "coding"),
        ("LONG CONTEXT", "long_context"),
        ("Weird-Type", "weird_type"),
        # Observed contract, not an endorsement: a whitespace-only value is
        # truthy, so it bypasses the "general" fallback and normalizes to "".
        ("  ", ""),
    ],
)
def test_normalization_strips_lowercases_and_replaces_separators(raw, expected):
    assert normalize_family({"kind": raw}) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("code", "coding"),
        ("code_review", "coding"),
        ("research", "reasoning"),
        ("analysis", "reasoning"),
        ("tools", "tool_use"),
        ("tool", "tool_use"),
        ("summary", "summarization"),
        ("summarize", "summarization"),
        ("compress", "compression"),
        ("extract", "extraction"),
        ("context", "long_context"),
    ],
)
def test_declared_aliases_are_canonicalized(raw, expected):
    assert normalize_family({"task_family": raw}) == expected


def test_payload_may_be_a_json_encoded_object():
    task = {"payload": '{"task_family": "Research"}', "kind": "coding"}
    assert normalize_family(task) == "reasoning"


def test_malformed_or_non_object_json_payload_falls_through():
    assert normalize_family({"payload": "{not json", "kind": "Extract"}) == "extraction"
    assert normalize_family({"payload": "[1, 2]", "kind": "compress"}) == "compression"


def test_payload_json_object_is_used_when_payload_is_empty():
    task = {
        "payload": {},
        "payload_json": {"workload_class": "analysis"},
        "kind": "coding",
    }
    assert normalize_family(task) == "reasoning"
