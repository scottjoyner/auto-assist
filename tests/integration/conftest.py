"""Integration test fixtures for cross-service health checks.

By default the health clients talk to an in-process ``httpx.MockTransport``
stub: the health contract is exercised offline and does not depend on three
live services being up. Set ``ASSISTX_LIVE_HEALTH=1`` to route the exact same
fixtures at real services via ASSISTX_URL / ROUTER_URL / ASSIGN_URL.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest

ASSISTX_URL = os.getenv("ASSISTX_URL", "http://localhost:8000")
ROUTER_URL = os.getenv("ROUTER_URL", "http://localhost:8088")
ASSIGN_URL = os.getenv("ASSIGN_URL", "http://localhost:8090")

_BASE_URLS = {"assistx": ASSISTX_URL, "router": ROUTER_URL, "assign": ASSIGN_URL}
_LIVE = os.getenv("ASSISTX_LIVE_HEALTH", "").strip().lower() in {"1", "true", "yes", "on"}


def _assistx_health_payload() -> dict[str, Any]:
    """Minimal deterministic projection of ``assistx.runtime.build_runtime_health``."""
    return {
        "ok": True,
        "status": "ok",
        "service": "auto-assist",
        "version": "offline-stub",
        "profile": "test",
        "dependencies": {
            "redis": {"status": "ok"},
            "neo4j": {"status": "ok"},
            "llm": {"status": "ok"},
        },
        "overlay": {"ok": True, "status": "skipped"},
        "configuration": {"ok": True},
    }


_PAYLOADS: dict[str, Callable[[], dict[str, Any]]] = {
    "assistx": _assistx_health_payload,
    "router": lambda: {"ok": True, "status": "ok", "service": "auto-router"},
    "assign": lambda: {"ok": True, "status": "ok", "service": "auto-assign"},
}


def _trace_headers(request: httpx.Request) -> dict[str, str]:
    """Mirror ``install_logging_middleware``: echo cid, trace id falls back to cid."""
    cid = request.headers.get("X-Correlation-ID") or str(uuid.uuid4())
    return {
        "X-Correlation-ID": cid,
        "X-Trace-ID": request.headers.get("X-Trace-ID") or cid,
    }


class HealthStub:
    """In-process health endpoint with a deterministic unreachable switch."""

    def __init__(self) -> None:
        self.unreachable: set[str] = set()

    def handler(self, service: str) -> Callable[[httpx.Request], httpx.Response]:
        def _handle(request: httpx.Request) -> httpx.Response:
            if service in self.unreachable:
                raise httpx.ConnectError(f"offline stub: {service} is unreachable", request=request)
            return httpx.Response(
                200,
                json=_PAYLOADS[service](),
                headers=_trace_headers(request),
                request=request,
            )

        return _handle

    def client(self, service: str) -> httpx.Client:
        if _LIVE:
            return httpx.Client(base_url=_BASE_URLS[service], timeout=10)
        return httpx.Client(
            base_url=_BASE_URLS[service],
            transport=httpx.MockTransport(self.handler(service)),
            timeout=10,
        )


@pytest.fixture
def health_stub() -> HealthStub:
    """Mutable stub behind the offline health clients."""
    return HealthStub()


@pytest.fixture
def assistx_client(health_stub: HealthStub):
    client = health_stub.client("assistx")
    yield client
    client.close()


@pytest.fixture
def router_client(health_stub: HealthStub):
    client = health_stub.client("router")
    yield client
    client.close()


@pytest.fixture
def assign_client(health_stub: HealthStub):
    client = health_stub.client("assign")
    yield client
    client.close()


@pytest.fixture
def offline_assistx_client(health_stub: HealthStub):
    """Always-stubbed AssistX health client, even in live mode."""
    client = httpx.Client(
        base_url=ASSISTX_URL,
        transport=httpx.MockTransport(health_stub.handler("assistx")),
        timeout=10,
    )
    yield client
    client.close()


@pytest.fixture
def offline_router_client(health_stub: HealthStub):
    """Always-stubbed router health client, even in live mode."""
    client = httpx.Client(
        base_url=ROUTER_URL,
        transport=httpx.MockTransport(health_stub.handler("router")),
        timeout=10,
    )
    yield client
    client.close()


@pytest.fixture
def offline_assign_client(health_stub: HealthStub):
    """Always-stubbed assign health client, even in live mode."""
    client = httpx.Client(
        base_url=ASSIGN_URL,
        transport=httpx.MockTransport(health_stub.handler("assign")),
        timeout=10,
    )
    yield client
    client.close()


@pytest.fixture
def unreachable_assistx_client():
    """A health client whose transport always refuses the connection."""

    def _refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline stub: assistx is unreachable", request=request)

    client = httpx.Client(
        base_url=ASSISTX_URL,
        transport=httpx.MockTransport(_refuse),
        timeout=10,
    )
    yield client
    client.close()
