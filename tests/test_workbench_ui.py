from pathlib import Path
import os

from fastapi.testclient import TestClient

import pytest

pytest.importorskip("langgraph", reason="assistx.api requires the optional langgraph dependency")
from assistx.api_router import app
from fastapi_route_compat import effective_routes

ROOT = Path(__file__).resolve().parents[1]
# Use the test runner's configured operator credentials rather than a
# historical fixture password that differs from GitHub CI. This is test-only:
# no runtime relaxation of Basic auth or trusted proxy headers.
AUTH = (
    os.environ.get("BASIC_AUTH_USER", "neo4j"),
    os.environ.get("BASIC_AUTH_PASS", "redacted-rotate-credentials"),
)


def test_production_asgi_exposes_mobile_agent_contract_before_operator_use():
    """The live api_router:app must mount the routes, not merely define them."""
    expected = {
        "/api/v1/auth/whoami": "GET",
        "/api/v1/runtime/catalog": "GET",
        "/api/v1/model/chat/completions": "POST",
        "/api/v1/agent/chat/completions": "POST",
    }
    for path, method in expected.items():
        matches = [
            route for route in effective_routes(app)
            if getattr(route, "path", None) == path
            and method in (getattr(route, "methods", None) or set())
        ]
        assert len(matches) == 1, f"production mobile route missing or duplicated: {method} {path}"

    # An unauthenticated request must not proceed into Hermes, model routing,
    # or catalog lookup. OPTIONS proves path existence without executing it.
    client = TestClient(app)
    assert client.options("/api/v1/agent/chat/completions").status_code == 405
    assert client.options("/api/v1/model/chat/completions").status_code == 405
    assert client.get("/api/v1/auth/whoami").status_code in {401, 403}


def test_workbench_route_renders_chat_first_surface():
    client = TestClient(app)

    response = client.get("/workbench", auth=AUTH)

    assert response.status_code == 200
    assert "Agent Workbench" in response.text
    assert 'id="workbench-messages"' in response.text
    assert 'id="workbench-composer"' in response.text
    assert 'id="workbench-drawer"' in response.text
    assert "/static/js/workbench.js" in response.text
    assert "/static/css/workbench.css" in response.text




def test_workbench_rejects_wrong_basic_identity_without_proxy_bypass():
    client = TestClient(app)
    response = client.get("/workbench", auth=(AUTH[0], "deliberately-incorrect-test-password"))
    assert response.status_code == 401

def test_workbench_uses_existing_hermes_agent_boundary_only():
    script = (ROOT / "static" / "js" / "workbench.js").read_text(encoding="utf-8")

    assert "/api/v1/agent/chat/completions" in script
    assert "model: 'agent:auto'" in script
    assert "X-Hermes-Session-Id" in script
    assert "X-Hermes-Session-Resumed" in script
    assert "X-Hermes-Session-Key" in script
    assert "sessionStorage" in script

    # The workbench must not invent a direct-model bypass around AssistX routing.
    assert "/api/llm/stream" not in script
    assert "/api/v1/model/chat/completions" not in script


def test_workbench_context_drawer_is_read_only():
    script = (ROOT / "static" / "js" / "workbench.js").read_text(encoding="utf-8")

    assert "fetch('/api/sessions?limit=8'" in script
    assert "fetch('/api/dispatches?limit=8'" in script
    assert "shell.onSnapshot(renderSnapshot)" in script

    for mutation_path in (
        "/api/dispatches/",
        "/api/fleet/self-healing/reconcile",
        "/api/fleet/migrations",
        "/preempt",
        "/migrate",
        "/promote",
    ):
        assert mutation_path not in script


def test_workbench_is_responsive_and_reachable_from_shell():
    styles = (ROOT / "static" / "css" / "workbench.css").read_text(encoding="utf-8")
    base = (ROOT / "templates" / "base.html").read_text(encoding="utf-8")

    assert ".workbench-layout" in styles
    assert "@media (max-width: 900px)" in styles
    assert "position: fixed" in styles
    assert 'href="/workbench"' in base


def test_workbench_template_keeps_instrumentation_separate_from_chat():
    template = (ROOT / "templates" / "workbench.html").read_text(encoding="utf-8")

    assert "authoritative routing unchanged" in template
    assert "read-only instrumentation" in template
    assert 'data-tab="execution"' in template
    assert 'data-tab="sessions"' in template
    assert 'data-tab="fleet"' in template
