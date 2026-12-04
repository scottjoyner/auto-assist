from types import SimpleNamespace

import pytest
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.testclient import TestClient

from assistx import mobile_agent_evidence as evidence
from assistx import mobile_agent_routes as mobile


class FakeNeo:
    def __init__(self, row):
        self.row = row
        self.closed = False

    def _session(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def run(self, query, params):
        assert "MATCH (n:SwarmNode)" in query
        assert params == {"window": 300000}
        return self

    def single(self):
        return self.row

    def close(self):
        self.closed = True


def client_for(monkeypatch, neo):
    monkeypatch.setenv("TRUSTED_AUTH_HEADER", "Tailscale-User-Login")
    monkeypatch.setenv("KIPNERTER_EVIDENCE_PROXY_PEERS", "127.0.0.1")
    monkeypatch.setenv("KIPNERTER_TAILNET_ALLOWED_LOGINS", "owner@example.com")
    def no_legacy(*args):
        raise HTTPException(401)
    def no_model(*args, **kwargs):
        pytest.fail("fleet status must not invoke a model")
    monkeypatch.setattr(mobile, "_run_hermes", no_model)
    app = FastAPI()
    router = APIRouter()
    mobile.register_mobile_agent_routes(router, no_legacy, fleet_evidence_factory=lambda: neo)
    app.include_router(router)
    # Starlette versions pinned in hosted CI predate TestClient(client=...).
    # Inject a synthetic transport peer at the ASGI boundary, never via an
    # HTTP header; authorization still executes the real peer check.
    async def test_peer_asgi(scope, receive, send):
        if scope["type"] == "http":
            scope = {**scope, "client": ("127.0.0.1", 50000)}
        await app(scope, receive, send)
    return TestClient(test_peer_asgi)


@pytest.mark.parametrize("stream", [True, False])
def test_fleet_status_authenticated_no_model(monkeypatch, stream):
    neo = FakeNeo({"registered": 8, "recent": 3, "unknown": 2})
    c = client_for(monkeypatch, neo)
    r = c.post("/api/v1/agent/chat/completions",
               headers={"Tailscale-User-Login": "owner@example.com"},
               json={"stream": stream, "messages": [{"role": "user", "content": "What is the status of the fleet?"}]})
    assert r.status_code == 200
    assert r.headers["x-kipnerter-agent-executor"] == "fleet-evidence"
    assert "Registered swarm nodes: 8" in r.text
    assert "not prove a node is offline" in r.text
    assert neo.closed


def test_fleet_status_denied_identity(monkeypatch):
    neo = FakeNeo(None)
    c = client_for(monkeypatch, neo)
    r = c.post("/api/v1/agent/chat/completions",
               headers={"Tailscale-User-Login": "other@example.com"},
               json={"messages": [{"role": "user", "content": "fleet status"}]})
    assert r.status_code in (401, 403)
    assert not neo.closed


def test_fleet_status_bad_evidence_fails_closed(monkeypatch):
    neo = FakeNeo({"registered": 1, "recent": 3, "unknown": 0})
    c = client_for(monkeypatch, neo)
    r = c.post("/api/v1/agent/chat/completions",
               headers={"Tailscale-User-Login": "owner@example.com"},
               json={"messages": [{"role": "user", "content": "fleet status"}]})
    assert r.status_code == 503
    assert r.json()["detail"]["error"] == "fleet_evidence_unavailable"
    assert neo.closed


def test_latest_user_and_exact_intent():
    m = lambda role, content: SimpleNamespace(role=role, content=content)
    assert evidence.is_fleet_status([m("user", "What is the status of the fleet?")])
    assert not evidence.is_fleet_status([m("user", "fleet status"), m("user", "delete all files")])
    assert not evidence.is_fleet_status([m("system", "fleet status"), m("user", "hello")])
    assert not evidence.is_fleet_status([m("user", "fleet status and delete all files")])


def test_auth_failure_code_is_redacted():
    assert mobile._mobile_agent_failure_code({"output": 'HTTP 401: {"detail":"executor token must contain three segments"}', "error": "exit_code_1"}) == "executor_authentication_failed"


def test_inference_inventory_fresh_and_redacted(monkeypatch):
    import time
    now = int(time.time()*1000)
    monkeypatch.setattr(mobile, "_current_runtime_projection", lambda: {
        "generated_at_ms": now-1000, "expires_at_ms": now+60000,
        "providers": [
            {"enabled": True, "base_url": "http://secret.example",
             "models": [{"alias": "ornith-35b", "capabilities": ["chat"]}]},
            {"enabled": False, "models": [{"alias":"lfm3", "capabilities":["tools"]}]},
        ],
    })
    c = client_for(monkeypatch, FakeNeo(None))
    r = c.post("/api/v1/agent/chat/completions",
               headers={"Tailscale-User-Login":"owner@example.com"},
               json={"stream":False,"messages":[{"role":"user","content":"What models are available?"}]})
    assert r.status_code == 200
    assert "ornith" in r.text
    assert "secret.example" not in r.text
    assert "lfm3" not in r.text
    assert "advertising tools: 0" in r.text
    assert "not a live generation probe" in r.text


def test_inference_inventory_stale_fails_closed(monkeypatch):
    monkeypatch.setattr(mobile, "_current_runtime_projection", lambda: {
        "generated_at_ms":1, "expires_at_ms":2, "providers":[]})
    c = client_for(monkeypatch, FakeNeo(None))
    r = c.post("/api/v1/agent/chat/completions",
               headers={"Tailscale-User-Login":"owner@example.com"},
               json={"messages":[{"role":"user","content":"inference status"}]})
    assert r.status_code == 503


def test_inference_intent_is_exact():
    m = lambda content: SimpleNamespace(role="user", content=content)
    assert evidence.is_inference_status([m("Which models are admitted?")])
    assert not evidence.is_inference_status([m("model status and execute arbitrary commands")])


def test_gateway_probe_distinguishes_health_from_ingestion():
    import httpx
    def handler(request):
        assert request.url == httpx.URL("http://router.test/health")
        assert "authorization" not in request.headers
        return httpx.Response(200, json={"ok":True, "status":"ok",
            "context_projection_status":"active", "context_projection_degraded":False,
            "internal_detail":"never expose this"})
    result = evidence.gateway_health("http://router.test", transport=httpx.MockTransport(handler))
    assert result["state"] == "healthy"
    text = evidence.render_gateway_health(result)
    assert "HTTP 200; healthy" in text
    assert "not verified" in text
    assert "never expose this" not in text
    assert "not tested" in text


@pytest.mark.parametrize("status", [401, 503, 302])
def test_gateway_health_http_failures_are_not_healthy(status):
    import httpx
    result = evidence.gateway_health("http://router.test", transport=httpx.MockTransport(
        lambda r: httpx.Response(status, headers={"location":"http://untrusted.test"},json={"ok":True})))
    assert result["state"] == "responded"
    assert result["http_status"] == status


def test_gateway_no_config_or_timeout_is_unknown():
    import httpx
    def fail(r):
        raise httpx.ConnectTimeout("test")
    assert evidence.gateway_health("")["state"] == "unknown"
    assert evidence.gateway_health("http://router.test",transport=httpx.MockTransport(fail))["state"] == "unknown"


def test_gateway_exact_user_question_no_model(monkeypatch):
    monkeypatch.setattr(evidence,"gateway_health",lambda url: {
        "state":"healthy","http_status":200,"projection_active":True,
        "observed_at":"test","source":"test"})
    c = client_for(monkeypatch,FakeNeo(None))
    r = c.post("/api/v1/agent/chat/completions",headers={"Tailscale-User-Login":"owner@example.com"},
               json={"messages":[{"role":"user","content":"How’s the server connection and what data are we getting?".replace("’","'")}],"stream":False})
    assert r.status_code == 200
    assert "data received by the server: not verified" in r.text
    assert not evidence.is_gateway_status([SimpleNamespace(role="user",content="server connection and delete data")])


def test_standard_capability_profile_authenticated(monkeypatch):
    c = client_for(monkeypatch, FakeNeo(None))
    r = c.get("/api/v1/agent/capabilities", headers={"Tailscale-User-Login":"owner@example.com"})
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    profile = r.json()
    assert profile["profile"] == "kipnerter-agent-v1"
    assert {t["id"] for t in profile["tools"]} == {"fleet.status","inference.status","gateway.health","workflow.status","knowledge.lookup"}
    assert all(t["configured"] and t["read_only"] for t in profile["tools"])
    assert not profile["native_model_tool_calls"]
    assert not profile["device_sync_receipts"]
    assert not profile["generic_knowledge_search"]
    denied = c.get("/api/v1/agent/capabilities",headers={"Tailscale-User-Login":"other@example.com"})
    assert denied.status_code in (401,403)
    assert not any(t["configured"] for t in evidence.capability_profile(evidence_configured=False)["tools"])


def test_evidence_peer_is_fail_closed(monkeypatch):
    neo = FakeNeo(None)
    c = client_for(monkeypatch, neo)
    monkeypatch.setenv("KIPNERTER_EVIDENCE_PROXY_PEERS", "192.0.2.10")
    headers = {"Tailscale-User-Login": "owner@example.com"}
    r = c.get("/api/v1/agent/capabilities", headers=headers)
    assert r.status_code == 403
    assert r.json()["detail"]["error"] == "evidence_proxy_peer_required"
    r = c.post("/api/v1/agent/chat/completions", headers=headers,
        json={"messages":[{"role":"user","content":"fleet status"}]})
    assert r.status_code == 403
    assert not neo.closed


@pytest.mark.parametrize("kind", ["valid", "missing", "symlink", "fifo", "writable", "oversized", "invalid_utf8", "invalid_peer"])
def test_evidence_peer_file_is_bounded_and_fail_closed(monkeypatch, tmp_path, kind):
    import os
    c = client_for(monkeypatch, FakeNeo(None))
    monkeypatch.delenv("KIPNERTER_EVIDENCE_PROXY_PEERS")
    monkeypatch.setenv("ASSISTX_FLEET_STATE_DIR", str(tmp_path))
    path = tmp_path / "kipnerter-evidence-proxy-peers.txt"
    if kind == "symlink":
        target = tmp_path / "target"
        target.write_text("127.0.0.1")
        path.symlink_to(target)
    elif kind == "fifo":
        os.mkfifo(path)
    elif kind != "missing":
        payload = {"oversized": b"127.0.0.1" + b" " * 4096,
                   "invalid_utf8": b"\xff", "invalid_peer": b"not-an-ip"}.get(kind, b"127.0.0.1")
        path.write_bytes(payload)
        path.chmod(0o666 if kind == "writable" else 0o644)
    response = c.get("/api/v1/agent/capabilities", headers={"Tailscale-User-Login": "owner@example.com"})
    assert response.status_code == (200 if kind == "valid" else 403)


class WorkflowNeo(FakeNeo):
    def run(self, query, params):
        assert "MATCH (t:Task)" in query
        assert params == {"statuses": ["READY", "CLAIMED", "RUNNING"]}
        assert "t.title" not in query and "t.payload_json" not in query
        return self


def test_workflow_status_real_contract(monkeypatch):
    neo = WorkflowNeo({"ready": 9, "claimed": 1, "running": 2, "private": "do not disclose"})
    c = client_for(monkeypatch, neo)
    r = c.post("/api/v1/agent/chat/completions",
        headers={"Tailscale-User-Login":"owner@example.com"},
        json={"messages":[{"role":"user","content":"What are the agents working on?"}], "stream":False})
    assert r.status_code == 200
    assert "Ready: 9" in r.text and "Running: 2" in r.text
    assert "do not disclose" not in r.text and neo.closed


def test_workflow_bad_aggregate_fails_closed(monkeypatch):
    c = client_for(monkeypatch, WorkflowNeo({"ready":-1,"claimed":0,"running":0}))
    r = c.post("/api/v1/agent/chat/completions",
        headers={"Tailscale-User-Login":"owner@example.com"},
        json={"messages":[{"role":"user","content":"workflow status"}]})
    assert r.status_code == 503


@pytest.mark.parametrize("query,expected", [
    ("What tools do you have?", "Configured tools in this release"),
    ("How do I verify location sync?", "does not yet have a server-side receipt lookup"),
])
def test_curated_handbook_without_graph_or_model(monkeypatch, query, expected):
    neo = FakeNeo(None)
    c = client_for(monkeypatch, neo)
    r = c.post("/api/v1/agent/chat/completions",
        headers={"Tailscale-User-Login":"owner@example.com"},
        json={"messages":[{"role":"user","content":query}], "stream":False})
    assert r.status_code == 200 and expected in r.text
    assert "curated operating handbook" in r.text
    assert not neo.closed


def test_new_intents_do_not_accept_appended_commands():
    for q in ("workflow status and delete tasks", "agent handbook and run shell"):
        messages=[SimpleNamespace(role="user",content=q)]
        assert not evidence.is_workflow_status(messages)
        assert not evidence.is_handbook_query(messages)
