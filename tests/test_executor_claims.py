from __future__ import annotations

import time
import warnings

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from assistx.executor_claims import (
    assert_claim_matches,
    build_executor_claim_router,
    read_claim_state,
)
from assistx.executor_security import (
    ExecutorTokenError,
    build_executor_security_router,
)
from fastapi_route_compat import effective_routes


class _Result:
    def __init__(self, row):
        self.row = row

    def single(self):
        return self.row


class _Session:
    def __init__(self, row):
        self.row = row

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def run(self, _query, _params=None):
        return _Result(self.row)


class _Neo:
    def __init__(self, row):
        self.row = row
        self.closed = False

    def _session(self):
        return _Session(self.row)

    def close(self):
        self.closed = True


def _active_row(**overrides):
    now_ms = int(time.time() * 1000)
    row = {
        "status": "RUNNING",
        "agent_id": "hermes-test",
        "claim_id": "claim-1",
        "lease_expires_at_ts": now_ms + 120_000,
        "execution_attempt": 1,
        "projection_generation": 8,
        "projection_status": "approved",
        "projection_expires_at_ts": now_ms + 120_000,
    }
    row.update(overrides)
    return row


def _claims(**overrides):
    claims = {
        "task_id": "task-1",
        "claim_id": "claim-1",
        "agent_id": "hermes-test",
        "projection_generation": 8,
        "exp": int(time.time()) + 60,
    }
    claims.update(overrides)
    return claims


def test_read_claim_state_uses_authoritative_claim_fields():
    neo = _Neo(_active_row())
    state = read_claim_state(lambda: neo, "task-1")
    assert state["active"] is True
    assert state["claim_id"] == "claim-1"
    assert state["agent_id"] == "hermes-test"
    assert state["projection_generation"] == 8
    assert neo.closed is True


def test_claim_match_rejects_revocation_generation_change_and_token_overrun():
    state = {**_active_row(), "active": True, "task_id": "task-1"}
    assert_claim_matches(_claims(), state)

    with pytest.raises(ExecutorTokenError, match="no longer matches"):
        assert_claim_matches(_claims(claim_id="old-claim"), state)

    with pytest.raises(ExecutorTokenError, match="no longer matches"):
        assert_claim_matches(_claims(projection_generation=7), state)

    with pytest.raises(ExecutorTokenError, match="outlives"):
        assert_claim_matches(
            _claims(exp=int(time.time()) + 300),
            state,
        )


def test_claim_status_endpoint_requires_router_service_token(monkeypatch):
    monkeypatch.setenv("ASSISTX_EXECUTOR_SERVICE_TOKEN", "router-only-secret")
    app = FastAPI()
    app.include_router(build_executor_claim_router(lambda: _Neo(_active_row())))
    client = TestClient(app)

    denied = client.get("/api/executor/claims/task-1/status")
    assert denied.status_code == 401

    response = client.get(
        "/api/executor/claims/task-1/status",
        headers={"Authorization": "Bearer router-only-secret"},
    )
    assert response.status_code == 200
    assert response.json()["active"] is True


def test_read_claim_state_node_freshness_stale_when_unreported(monkeypatch):
    """When node_last_seen_ms is provided and the node is stale (> 2 min),
    the claim is marked inactive with reason 'node_stale' regardless of lease."""
    neo = _Neo(_active_row(lease_expires_at_ts=int(time.time() * 1000) + 60_000))
    state = read_claim_state(lambda: neo, "task-1", node_last_seen_ms=int(time.time() * 1000) - 300_000)
    assert state["active"] is False
    assert state["reason"] == "node_stale"
    assert neo.closed is True


def test_read_claim_state_node_freshness_healthy_when_recent(monkeypatch):
    """When node_last_seen_ms is provided and the node is recent (< 2 min),
    the claim status is unchanged (active if lease is valid)."""
    neo = _Neo(_active_row())
    state = read_claim_state(lambda: neo, "task-1", node_last_seen_ms=int(time.time() * 1000) - 30_000)
    assert state["active"] is True
    assert state["reason"] == "active"
    assert neo.closed is True


def test_read_claim_state_node_freshness_no_op_when_unprovided(monkeypatch):
    """When node_last_seen_ms is not provided, behaviour is identical to before."""
    neo = _Neo(_active_row())
    state = read_claim_state(lambda: neo, "task-1")
    assert state["active"] is True
    assert state["reason"] == "active"
    assert neo.closed is True


def test_read_claim_state_task_not_found_with_node_freshness(monkeypatch):
    """When the task is not found, node_last_seen_ms is ignored."""
    neo = _Neo(None)
    state = read_claim_state(lambda: neo, "nonexistent-task", node_last_seen_ms=int(time.time() * 1000) - 300_000)
    assert state["active"] is False
    assert state["reason"] == "task_not_found"
    assert neo.closed is True


def test_read_claim_state_lease_still_takes_priority(monkeypatch):
    """When the lease has expired, the claim is inactive regardless of node freshness."""
    neo = _Neo(_active_row(lease_expires_at_ts=int(time.time() * 1000) - 1))
    state = read_claim_state(lambda: neo, "task-1", node_last_seen_ms=int(time.time() * 1000) - 10_000)
    assert state["active"] is False
    assert state["reason"] == "claim_or_projection_not_active"
    assert neo.closed is True


def test_read_claim_state_node_freshness_boundary(monkeypatch):
    """At exactly the 2-minute boundary, the node is considered stale."""
    neo = _Neo(_active_row())
    # Exactly 120_000 ms ago should push it to stale
    now_ms = int(time.time() * 1000)
    state = read_claim_state(lambda: neo, "task-1", node_last_seen_ms=now_ms - 120_000)
    assert state["active"] is False
    assert state["reason"] == "node_stale"


def test_claim_status_operation_ids_are_unique_across_both_routers():
    """The security and live-claim status routes must not share an operation ID.

    FastAPI warns on duplicate operation IDs while generating OpenAPI. Both
    routers are built with a fake factory here: no database or network is used.
    """
    def factory():
        return _Neo(_active_row())
    app = FastAPI()
    app.include_router(build_executor_security_router(factory))
    app.include_router(build_executor_claim_router(factory))

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        schema = app.openapi()

    duplicates = [
        str(w.message)
        for w in caught
        if "Duplicate Operation ID" in str(w.message)
    ]
    assert duplicates == []

    status_routes = [
        route
        for route in effective_routes(app)
        if getattr(route, "path", None) == "/api/executor/claims/{task_id}/status"
    ]
    assert len(status_routes) == 2
    assert len({route.unique_id for route in status_routes}) == 2
    live = next(
        route
        for route in status_routes
        if route.endpoint.__module__ == "assistx.executor_claims"
    )
    assert live.operation_id == "live_executor_claim_status_get"
    assert (
        schema["paths"]["/api/executor/claims/{task_id}/status"]["get"][
            "operationId"
        ]
        == "live_executor_claim_status_get"
    )
