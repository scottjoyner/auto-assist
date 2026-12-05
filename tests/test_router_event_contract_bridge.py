import uuid
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException

from assistx import swarm_routes


class _FakeNeo:
    def close(self):
        pass


def test_router_event_endpoint_preserves_source_identity_and_occurred_at(monkeypatch):
    captured = {}
    occurred_at = "2026-12-04T19:53:57+00:00"
    monkeypatch.setattr(swarm_routes, "_neo", lambda: _FakeNeo())
    monkeypatch.setattr(
        swarm_routes,
        "record_event",
        lambda neo, event: {"accepted": True, "event_id": event["event_id"]},
    )

    def capture_trace(neo, envelope, **kwargs):
        captured["envelope"] = envelope
        captured.update(kwargs)
        return "synthetic-trace-id"

    monkeypatch.setattr(swarm_routes, "record_trace_from_envelope", capture_trace)
    event_id = "synthetic-router-event-1"
    body = {
        "event_id": event_id,
        "event_type": "router.execution_stage.completed",
        "source_repo": "auto-router",
        "source_service": "auto-router",
        "node_id": "x1-370",
        "occurred_at": occurred_at,
        "idempotency_key": "synthetic-idempotency-1",
        "schema_version": "2026-06-08.v1",
        "subject": {"kind": "event", "id": event_id},
        "payload": {"output_tokens": 17},
        "artifact_refs": [],
        "metadata": {},
        "privacy": {"pii": False, "privacy_class": "internal", "retention_class": "keep"},
        "correlation_id": str(uuid.uuid4()),
        "links": [{
            "rel": "FOR_TASK",
            "target_type": "Task",
            "target_id": "synthetic-task-1",
        }],
    }
    response = swarm_routes.api_events(
        swarm_routes.EventEnvelopeIn(**body),
        user="synthetic-test",
    )

    assert response["accepted"] is True
    assert captured["source"] == "auto-router"
    assert captured["source_event_id"] == event_id
    assert captured["envelope"].ts == datetime.fromisoformat(occurred_at).astimezone(timezone.utc)
    assert captured["envelope"].links[0].target_id == "synthetic-task-1"


def test_router_event_endpoint_rejects_unapproved_trace_link_before_writes(monkeypatch):
    class NeverOpenNeo:
        def __call__(self):
            raise AssertionError("invalid links must fail before opening Neo4j")

    monkeypatch.setattr(swarm_routes, "_neo", NeverOpenNeo())
    event_id = "synthetic-invalid-link-event"
    body = swarm_routes.EventEnvelopeIn(**{
        "event_id": event_id,
        "event_type": "router.synthetic",
        "source_repo": "auto-router",
        "source_service": "auto-router",
        "node_id": "x1-370",
        "occurred_at": "2026-12-04T19:53:57+00:00",
        "idempotency_key": "synthetic-invalid-link-key",
        "schema_version": "2026-06-08.v1",
        "subject": {"kind": "event", "id": event_id},
        "payload": {},
        "artifact_refs": [],
        "metadata": {},
        "privacy": {"pii": False, "privacy_class": "internal", "retention_class": "keep"},
        "correlation_id": str(uuid.uuid4()),
        "links": [{
            "rel": "FOR_TASK) DETACH DELETE n //",
            "target_type": "Task",
            "target_id": "synthetic-task",
        }],
    })
    with pytest.raises(HTTPException) as exc:
        swarm_routes.api_events(body, user="synthetic-test")
    assert exc.value.status_code == 422
