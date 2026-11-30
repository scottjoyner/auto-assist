"""Hermetic coverage for coordination metadata's fail-closed parsing and merge.

No runtime services, network, or credentials: every helper exercised here is a
pure function of its arguments. These checks pin the boundary behavior that
lets malformed/stringified caller data be normalized without ever trusting it.
"""

from assistx import coordination_metadata as cm


def test_json_dict_is_fail_closed_for_malformed_or_non_object_input():
    assert cm._json_dict({"a": 1}) == {"a": 1}
    assert cm._json_dict('{"a": 1}') == {"a": 1}
    for bad in ("", "   ", "not json", "[1, 2]", '{"a":', None, 7, [], b'{"a": 1}'):
        assert cm._json_dict(bad) == {}


def test_json_dict_returns_an_independent_copy():
    source = {"a": 1}
    parsed = cm._json_dict(source)
    parsed["a"] = 2
    assert source == {"a": 1}


def test_clean_str_normalizes_and_defaults_without_coercing_empty():
    assert cm._clean_str(None) == ""
    assert cm._clean_str("  value  ") == "value"
    assert cm._clean_str("   ", "fallback") == "fallback"
    assert cm._clean_str(0, "fallback") == "0"


def test_merge_lets_existing_sections_win_and_adds_only_supplied_sections():
    existing = {
        "request": {"event_id": "keep", "request_id": "old"},
        "task": {"title": "kept"},
        "extra": {"kept": True},
    }
    out = cm._merge_metadata(
        existing,
        request={"event_id": "derived", "new": 1},
        task={"title": "derived", "priority": "high"},
    )
    assert out["request"] == {"event_id": "keep", "request_id": "old", "new": 1}
    assert out["task"] == {"title": "kept", "priority": "high"}
    assert out["extra"] == {"kept": True}
    assert "context" not in out
    assert cm._merge_metadata({"request": {"a": 1}}, request=None) == {"request": {"a": 1}}


def test_event_request_metadata_parses_stringified_sections():
    meta = cm.build_event_request_metadata(
        {
            "idempotency_key": "evt-1",
            "event_type": "task.created",
            "source_repo": "auto-assist",
            "subject": '{"kind": "task", "id": "t-1"}',
            "privacy": {"pii": True, "privacy_class": "internal"},
        }
    )
    assert meta["request_id"] == meta["event_id"] == meta["idempotency_key"] == "evt-1"
    assert meta["subject_kind"] == "task"
    assert meta["subject_id"] == "t-1"
    assert meta["pii"] is True
    assert meta["privacy_class"] == "internal"


def test_event_request_metadata_does_not_trust_malformed_sections():
    meta = cm.build_event_request_metadata(
        {"event_id": "evt-2", "subject": "not json", "privacy": [1, 2]}
    )
    assert meta["subject_kind"] == "unknown"
    assert meta["subject_id"] == "evt-2"
    assert meta["pii"] is False
    assert meta["privacy_class"] == "unknown"


def test_task_request_metadata_parses_stringified_metadata_and_defaults():
    meta = cm.build_task_candidate_request_metadata(
        {
            "task_id": "t-1",
            "metadata": '{"source_repo": "repo-x", "source_event_id": "e-9", "source_task_id": "parent"}',
            "max_completion_tokens": 0,
        }
    )
    assert meta["request_id"] == meta["task_id"] == "t-1"
    assert meta["source_repo"] == "repo-x"
    assert meta["source_event_id"] == "e-9"
    assert meta["source_task_id"] == "parent"
    assert meta["max_completion_tokens"] == 700


def test_full_build_rejects_broken_existing_metadata_and_preserves_overrides():
    event_meta = cm.build_event_metadata({"event_id": "evt-3"}, existing="not json")
    assert event_meta["request"]["event_id"] == "evt-3"
    assert event_meta["context"]["contract"] == "assistx.event_metadata.v1"

    task_meta = cm.build_task_candidate_metadata(
        {"task_id": "t-2", "title": "derived"},
        existing={
            "request": {"source_repo": "operator-override"},
            "task": {"title": "operator-title"},
            "context": {"contract": "custom"},
        },
    )
    assert task_meta["request"]["source_repo"] == "operator-override"
    assert task_meta["task"]["title"] == "operator-title"
    assert task_meta["context"]["contract"] == "custom"
    assert task_meta["context"]["source"] == "assistx"
