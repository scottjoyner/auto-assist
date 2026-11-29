"""Hermetic coverage for swarm trace status/summary mapping.

``_derive_trace_state`` and ``_build_trace_summary`` are pure helpers used by
``get_trace()`` to turn stored TraceEvents into an operator-facing status and
summary. Unusable event data (non-dict events, non-string event types, or a
decoded payload that is not an object) used to crash the whole trace view or
smuggle fields in through loose ``in``/subscription coercion. These tests use
only local dictionaries -- no Neo4j, network, or environment.
"""

import pytest

from assistx.swarm_core import _build_trace_summary, _derive_trace_state


@pytest.mark.parametrize(
    "events",
    [
        [],
        [{}],
        [{"event_type": None}],
        [{"event_type": 123}],
        [{"event_type": ""}],
        [{"event_type": "   "}],
        ["garbage"],
        [{"event_type": "assignment.completed"}, "garbage"],
        [{"event_type": "some.unknown.event"}],
    ],
)
def test_derive_trace_state_fails_closed_on_unusable_latest_event(events):
    assert _derive_trace_state(events) == "pending"


@pytest.mark.parametrize(
    "event_type,expected",
    [
        ("assignment.completed", "completed"),
        ("assignment.failed", "failed"),
        ("route.blocked", "blocked"),
        ("assignment.expired", "expired"),
        ("assignment.released", "pending_assignment"),
        ("assignment.heartbeat", "running"),
        ("assignment.claimed", "running"),
        ("route.selected", "pending_assignment"),
        ("router.route_decision", "pending_assignment"),
        ("dispatch.accepted", "pending_route"),
        ("voice.auth.rejected", "rejected"),
        ("dispatch.rejected", "rejected"),
        ("assignment.requested", "pending_assignment"),
    ],
)
def test_derive_trace_state_maps_known_event_types(event_type, expected):
    assert _derive_trace_state([{"event_type": event_type}]) == expected


@pytest.mark.parametrize(
    "events",
    [
        ["garbage"],
        [{"event_type": None, "payload_json": "{}"}],
        [{"event_type": 123, "payload_json": "{}"}],
        [{"event_type": ["route.selected"], "payload_json": "{}"}],
    ],
)
def test_build_trace_summary_fails_closed_on_unusable_event_types(events):
    # Must not raise; an unusable event contributes no summary fields at all.
    assert _build_trace_summary(events) == {}


@pytest.mark.parametrize(
    "payload_json",
    [
        '["lane"]',
        '"lane=fast"',
        "5",
        "true",
        "null",
        "not-json",
        "",
    ],
)
def test_build_trace_summary_fails_closed_on_unusable_payloads(payload_json):
    # The event type is still valid, so its status field survives, but a
    # non-object payload must not crash or contribute lane/model fields.
    summary = _build_trace_summary(
        [{"event_type": "route.selected", "payload_json": payload_json}]
    )
    assert summary == {"route": "selected"}
    assert "lane" not in summary
    assert "model" not in summary


def test_build_trace_summary_preserves_valid_object_payloads():
    events = [
        {
            "event_type": "route.selected",
            "payload_json": '{"lane": "fast", "model": "m1"}',
        },
        {
            "event_type": "assignment.claimed",
            "payload_json": '{"worker_id": "w1", "node_id": "n1"}',
        },
        {"event_type": "voice.auth.accepted", "payload_json": "{}"},
        {"event_type": "dispatch.accepted", "payload_json": "{}"},
    ]

    assert _build_trace_summary(events) == {
        "route": "selected",
        "lane": "fast",
        "model": "m1",
        "assignment": "claimed",
        "worker": "w1",
        "node_id": "n1",
        "voice_auth": "accepted",
        "dispatch": "accepted",
    }


def test_malformed_payload_does_not_taint_otherwise_valid_summary():
    events = [
        {"event_type": "route.selected", "payload_json": '["lane"]'},
        {
            "event_type": "route.selected",
            "payload_json": '{"lane": "fast"}',
        },
    ]

    assert _build_trace_summary(events) == {"route": "selected", "lane": "fast"}
