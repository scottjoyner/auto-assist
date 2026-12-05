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


def test_event_route_auth_uses_only_injected_service_auth_after_operator_401(monkeypatch):
    from fastapi import HTTPException
    from starlette.requests import Request

    request = Request({
        "type": "http",
        "method": "POST",
        "path": "/api/events",
        "headers": [(b"x-assistx-internal-token", b"synthetic-event-token")],
        "query_string": b"",
        "server": ("test", 80),
        "client": ("test", 1),
        "scheme": "http",
    })

    def operator_auth(_request, _credentials):
        raise HTTPException(status_code=401, detail="Unauthorized")

    def service_auth(candidate):
        if candidate.headers.get("X-AssistX-Internal-Token") == "synthetic-event-token":
            return "assistx-internal-service"
        raise HTTPException(status_code=401, detail="Unauthorized")

    monkeypatch.setattr(swarm_routes, "_injected_auth_dependency", operator_auth)
    monkeypatch.setattr(swarm_routes, "_injected_service_auth_dependency", service_auth)
    assert swarm_routes._event_auth(request, None) == "assistx-internal-service"
    # Service auth must not fall through to the general operator dependency.
    with pytest.raises(HTTPException) as scoped:
        swarm_routes._default_auth(request, None)
    assert scoped.value.status_code == 401

    invalid = Request({
        "type": "http",
        "method": "POST",
        "path": "/api/events",
        "headers": [(b"x-assistx-internal-token", b"wrong-token")],
        "query_string": b"",
        "server": ("test", 80),
        "client": ("test", 1),
        "scheme": "http",
    })
    with pytest.raises(HTTPException) as exc:
        swarm_routes._event_auth(invalid, None)
    assert exc.value.status_code == 401