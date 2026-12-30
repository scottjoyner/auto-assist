"""Offline contract tests for the pure coordination metadata shapers."""

from __future__ import annotations

import copy

from assistx.coordination_metadata import (
    _clean_str,
    _json_dict,
    _merge_metadata,
    build_event_metadata,
    build_event_request_metadata,
    build_task_candidate_metadata,
    build_task_candidate_request_metadata,
    build_task_candidate_task_metadata,
)


def test_json_dict_accepts_dicts_and_dict_json_only():
    source = {"a": 1}
    parsed = _json_dict(source)
    assert parsed == {"a": 1}
    parsed["a"] = 2
    assert source == {"a": 1}
    assert _json_dict('{"b": 2}') == {"b": 2}
    assert _json_dict("[1, 2]") == {}
    assert _json_dict("{not json") == {}
    assert _json_dict(None) == {}
    assert _json_dict(7) == {}


def test_clean_str_and_merge_keep_existing_sections_authoritative():
    assert _clean_str(None, "default") == "default"
    assert _clean_str("  tagged  ") == "tagged"
    assert _clean_str("   ", "default") == "default"

    existing = {"request": {"request_id": "pinned", "keep": 1}, "task": {"x": 2}}
    original = copy.deepcopy(existing)
    merged = _merge_metadata(
        existing,
        request={"request_id": "derived", "new": 3},
        context={"contract": "c"},
    )
    assert existing == original
    assert merged["request"] == {"request_id": "pinned", "new": 3, "keep": 1}
    assert merged["task"] == {"x": 2}
    assert merged["context"] == {"contract": "c"}
    from_json = _merge_metadata(
        '{"request": {"request_id": "from-json"}}',
        request={"request_id": "derived"},
    )
    assert from_json["request"]["request_id"] == "from-json"


def test_event_request_metadata_falls_back_to_idempotency_key():
    request = build_event_request_metadata(
        {
            "idempotency_key": "ik-1",
            "occurred_at": "2026-11-29T00:00:00Z",
            "event_type": " capture ",
            "privacy": {"pii": 1, "privacy_class": "private"},
        }
    )
    assert request["request_id"] == "ik-1"
    assert request["event_id"] == "ik-1"
    assert request["idempotency_key"] == "ik-1"
    assert request["request_kind"] == "event"
    assert request["event_type"] == "capture"
    assert request["occurred_at"] == "2026-11-29T00:00:00Z"
    assert request["subject_id"] == "ik-1"
    assert request["pii"] is True
    assert request["privacy_class"] == "private"


def test_event_request_metadata_parses_json_sections_and_defaults():
    request = build_event_request_metadata(
        {
            "event_id": "e-2",
            "subject": '{"kind": "speaker", "id": "sp-2"}',
            "privacy": '{"retention_class": "short"}',
            "occurred_at": "T2",
        }
    )
    assert request["request_id"] == "e-2"
    assert request["idempotency_key"] == "e-2"
    assert request["subject_kind"] == "speaker"
    assert request["subject_id"] == "sp-2"
    assert request["retention_class"] == "short"
    assert request["source_repo"] == "unknown"
    assert request["source_service"] == "unknown"
    assert request["schema_version"] == "1.0"
    assert request["pii"] is False


def test_task_request_metadata_request_id_precedence_and_defaults():
    base = {
        "occurred_at": "T3",
        "priority": "batch",
        "queue": "batch",
        "model": "m",
        "max_completion_tokens": 0,
    }
    by_task_id = build_task_candidate_request_metadata(
        {**base, "task_id": "task-1", "id": "other", "metadata": {"source_task_id": "src"}}
    )
    assert by_task_id["request_id"] == "task-1"
    assert by_task_id["task_id"] == "task-1"
    assert by_task_id["source_task_id"] == "src"

    by_id = build_task_candidate_request_metadata({**base, "id": "task-2", "metadata": {"source_task_id": "src"}})
    assert by_id["request_id"] == "task-2"

    by_source = build_task_candidate_request_metadata({**base, "metadata": {"source_task_id": "task-3"}})
    assert by_source["request_id"] == "task-3"
    assert by_source["source_task_id"] == "task-3"
    assert by_source["source_event_id"] == ""
    assert by_source["source_repo"] == "auto-assist"
    assert by_source["source_service"] == "assistx-router"
    assert by_source["node_id"] == "assistx-api"
    assert by_source["projection_kind"] == "backlog_candidate"
    assert by_source["privacy"] == "unknown"
    assert by_source["status"] == "unknown"
    assert by_source["max_completion_tokens"] == 700


def test_task_section_metadata_prompt_fallback_and_metadata_passthrough():
    metadata = {"source_repo": "repo", "source_event_id": "ev"}
    section = build_task_candidate_task_metadata(
        {
            "task_id": "task-4",
            "title": " Title ",
            "description": " Description ",
            "metadata": metadata,
        }
    )
    assert section["task_id"] == "task-4"
    assert section["title"] == "Title"
    assert section["prompt"] == "Description"
    assert section["metadata"] == metadata
    assert section["max_completion_tokens"] == 700

    no_description = build_task_candidate_task_metadata({"task_id": "task-5", "title": "Only title"})
    assert no_description["prompt"] == "Only title"


def test_event_metadata_keeps_context_contract_and_existing_section_authority():
    event = {
        "event_id": "e-6",
        "occurred_at": "T6",
        "payload": {"text": "must not be copied"},
    }
    existing = {"request": {"request_id": "pinned"}, "trace": "kept"}
    result = build_event_metadata(event, existing)
    assert result["context"] == {
        "contract": "assistx.event_metadata.v1",
        "source": "assistx",
    }
    assert result["request"]["request_id"] == "pinned"
    assert result["request"]["event_id"] == "e-6"
    assert result["trace"] == "kept"
    assert "text" not in result["request"]
    assert existing == {"request": {"request_id": "pinned"}, "trace": "kept"}


def test_task_candidate_metadata_merges_request_and_task_sections():
    task = {"task_id": "task-7", "title": "T7", "occurred_at": "T7"}
    result = build_task_candidate_metadata(task, {"request": {"request_id": "older"}})
    assert result["context"] == {
        "contract": "assistx.task_candidate_metadata.v1",
        "source": "assistx",
    }
    assert result["request"]["request_id"] == "older"
    assert result["request"]["request_kind"] == "task_candidate"
    assert result["request"]["task_id"] == "task-7"
    assert result["task"]["task_id"] == "task-7"
    assert result["task"]["title"] == "T7"
