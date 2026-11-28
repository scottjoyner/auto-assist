"""Integration test fixtures for cross-service health checks."""

from __future__ import annotations

import os
import socket
from urllib.parse import urlsplit

import httpx
import pytest

ASSISTX_URL = os.getenv("ASSISTX_URL", "http://localhost:8000")
ROUTER_URL = os.getenv("ROUTER_URL", "http://localhost:8088")
ASSIGN_URL = os.getenv("ASSIGN_URL", "http://localhost:8090")


def _require_live_service(name: str, url: str) -> None:
    """Skip rather than fail when a required live service is not up.

    These tests exercise deployed services, not in-process applications. A
    clean checkout (and CI without the compose stack) has nothing listening on
    these ports, so collection succeeds and the tests report a clear skip.
    The skip happens only when the service is unreachable; when it is up, the
    assertions run unchanged.
    """
    parts = urlsplit(url)
    host = parts.hostname or "127.0.0.1"
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        with socket.create_connection((host, port), timeout=2):
            return
    except OSError as exc:
        pytest.skip(f"{name} is not running at {url} ({exc})")


@pytest.fixture
def assistx_client() -> httpx.Client:
    _require_live_service("AssistX", ASSISTX_URL)
    return httpx.Client(base_url=ASSISTX_URL, timeout=10)


@pytest.fixture
def router_client() -> httpx.Client:
    _require_live_service("Router", ROUTER_URL)
    return httpx.Client(base_url=ROUTER_URL, timeout=10)


@pytest.fixture
def assign_client() -> httpx.Client:
    _require_live_service("Assign", ASSIGN_URL)
    return httpx.Client(base_url=ASSIGN_URL, timeout=10)
