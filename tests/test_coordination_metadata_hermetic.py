"""Hermetic coverage for event/task candidate metadata normalization.

The pure helpers in ``assistx.coordination_metadata`` turn stored events and
task candidates into request/task/context metadata used for linkage and audit.
An unusable ``max_completion_tokens`` (a non-numeric string, container,
boolean, non-finite float, negative/zero, or oversized budget) used to raise
``ValueError``/``TypeError`` out of ``int(value or 700)`` and take down the
whole ingestion path. These tests use only local dictionaries -- no Neo4j,
network, environment, or clock control is required for the assertions made.
"""

import pytest

from assistx.coordination_metadata import (
    build_event_metadata,
    build_event_request_metadata,
    build_task_candidate_metadata,
    build_task_candidate_request_metadata,
    build_task_candidate_task_metadata,
)

DEFAULT = 700
CEILING = 32768


@pytest.mark.parametrize(
    "unusable",
    [
        "abc",
        "12tokens",
        "1.5",
        "",
        "   ",
        ["700"],
        {"value": 700},
        True,
        False,
        0,
        -1,
        -999,
        1.5,
        float("nan"),
        float("inf"),
        float("-inf"),
        CEILING + 1,
        10**9,
    ],
)
def test_unusable_token_budget_fails_closed_to_default(unusable):
    task = {"task_id": "t1", "max_completion_tokens": unusable}

    assert build_task_candidate_request_metadata(task)["max_completion_tokens"] == DEFAULT
    assert build_task_candidate_task_metadata(task)["max_completion_tokens"] == DEFAULT
    assert build_task_candidate_metadata(task)["task"]["max_completion_tokens"] == DEFAULT


@pytest.mark.parametrize(
    "value,expected",
    [
        (None, DEFAULT),
        (256, 256),
        (4096, 4096),
        ("4096", 4096),
        ("  4096  ", 4096),
        (1, 1),
        (CEILING, CEILING),
    ],
)
def test_usable_token_budget_is_preserved(value, expected):
    task = {"task_id": "t1", "max_completion_tokens": value}
    assert build_task_candidate_request_metadata(task)["max_completion_tokens"] == expected


def test_missing_token_budget_uses_default():
    task = {"task_id": "t1"}
    assert build_task_candidate_request_metadata(task)["max_completion_tokens"] == DEFAULT
    assert build_task_candidate_task_metadata(task)["max_completion_tokens"] == DEFAULT


def test_event_metadata_assembly_never_crashes_on_malformed_sections():
    events = [
        {},
        {"event_id": "e1", "event_type": 123, "subject": ["not", "a", "dict"]},
        {"idempotency_key": "k1", "privacy": "not-json", "node_id": None},
        {"event_type": "signal.created", "subject": '{"kind": "node", "id": "n1"}',
         "privacy": '{"pii": true, "privacy_class": "restricted"}'},
    ]
    for event in events:
        request = build_event_request_metadata(event)
        composed = build_event_metadata(event, existing={"request": {"extra": "kept"}})
        assert request["request_kind"] == "event"
        assert isinstance(request["event_type"], str)
        assert composed["context"]["contract"] == "assistx.event_metadata.v1"
        assert composed["request"]["extra"] == "kept"


def test_task_candidate_metadata_never_crashes_on_malformed_metadata_field():
    candidates = [
        {"task_id": "t1", "metadata": ["not", "a", "dict"]},
        {"id": "t2", "metadata": '{"source_task_id": "s2"}'},
        {"title": "t3", "prompt": None, "description": 42},
        {},
    ]
    for task in candidates:
        metadata = build_task_candidate_metadata(task)
        assert metadata["context"]["contract"] == "assistx.task_candidate_metadata.v1"
        assert metadata["task"]["max_completion_tokens"] == DEFAULT
        assert metadata["request"]["max_completion_tokens"] == DEFAULT


def test_numeric_string_token_budget_is_not_a_float():
    # A float-shaped numeric string is not a clean integer and must fail closed
    # rather than being truncated to an integer by int().
    task = {"task_id": "t1", "max_completion_tokens": "700.0"}
    assert build_task_candidate_request_metadata(task)["max_completion_tokens"] == DEFAULT


def test_valid_task_budget_flows_through_full_assembly():
    task = {"task_id": "t1", "max_completion_tokens": 2048}
    full = build_task_candidate_metadata(task, existing={"task": {"custom": 1}})
    assert full["task"]["max_completion_tokens"] == 2048
    assert full["request"]["max_completion_tokens"] == 2048
    assert full["task"]["custom"] == 1
