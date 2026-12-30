"""Basic integration health tests.

By default the client fixtures use the offline stub in ``conftest.py`` so these
contract checks are deterministic. Set ``ASSISTX_LIVE_HEALTH=1`` to run them
against real services.
"""

from __future__ import annotations

import httpx
import pytest


def test_assistx_health(assistx_client: httpx.Client) -> None:
    resp = assistx_client.get("/health")
    assert resp.is_success, f"AssistX health failed: {resp.status_code}"
    data = resp.json()
    assert data.get("service") == "auto-assist"
    assert data.get("ok") is not False


def test_router_health(router_client: httpx.Client) -> None:
    resp = router_client.get("/health")
    assert resp.is_success, f"Router health failed: {resp.status_code}"
    data = resp.json()
    assert data.get("service") == "auto-router"


def test_assign_health(assign_client: httpx.Client) -> None:
    resp = assign_client.get("/health")
    assert resp.is_success, f"Assign health failed: {resp.status_code}"
    data = resp.json()
    assert data.get("status") in ("ok", "degraded")


def test_cross_service_health(assistx_client: httpx.Client) -> None:
    """AssistX health response includes deps status for router and other backends."""
    resp = assistx_client.get("/health")
    data = resp.json()
    deps = data.get("dependencies", {})
    for dep in ("redis",):
        assert dep in deps, f"Missing dep '{dep}' in AssistX health response"


def test_correlation_id_propagation(assistx_client: httpx.Client) -> None:
    """Correlation ID header is echoed back."""
    cid = "test-cid-integration"
    resp = assistx_client.get("/health", headers={"X-Correlation-ID": cid})
    assert resp.headers.get("X-Correlation-ID") == cid


def test_trace_id_propagation(assistx_client: httpx.Client) -> None:
    """Trace ID header is echoed back."""
    tid = "test-tid-integration"
    resp = assistx_client.get("/health", headers={"X-Trace-ID": tid})
    assert resp.headers.get("X-Trace-ID") == tid


# --- Offline harness contract -------------------------------------------------
# These tests exercise the stub itself and remain deterministic in live mode.


def test_health_stub_serves_all_three_services(
    offline_assistx_client: httpx.Client,
    offline_router_client: httpx.Client,
    offline_assign_client: httpx.Client,
) -> None:
    """The stub returns the healthy payload shape each service contract expects."""
    assistx = offline_assistx_client.get("/health")
    assert assistx.status_code == 200
    assert assistx.json()["service"] == "auto-assist"
    assert assistx.json()["dependencies"]["redis"]["status"] == "ok"
    assert offline_router_client.get("/health").json()["service"] == "auto-router"
    assert offline_assign_client.get("/health").json()["status"] in ("ok", "degraded")


def test_health_stub_echoes_trace_headers(offline_assistx_client: httpx.Client) -> None:
    """Correlation and trace ids are echoed like the production middleware."""
    resp = offline_assistx_client.get(
        "/health",
        headers={"X-Correlation-ID": "stub-cid", "X-Trace-ID": "stub-tid"},
    )
    assert resp.headers["X-Correlation-ID"] == "stub-cid"
    assert resp.headers["X-Trace-ID"] == "stub-tid"


def test_unreachable_health_raises_connect_error(
    unreachable_assistx_client: httpx.Client,
) -> None:
    """A refused health probe surfaces as ConnectError rather than a response."""
    with pytest.raises(httpx.ConnectError, match="unreachable"):
        unreachable_assistx_client.get("/health")


def test_health_stub_failure_switch_is_reversible(
    health_stub,
    offline_assistx_client: httpx.Client,
) -> None:
    """Toggling the stub flips one client from healthy to unreachable and back."""
    assert offline_assistx_client.get("/health").status_code == 200
    health_stub.unreachable.add("assistx")
    try:
        with pytest.raises(httpx.ConnectError):
            offline_assistx_client.get("/health")
    finally:
        health_stub.unreachable.discard("assistx")
    assert offline_assistx_client.get("/health").status_code == 200
