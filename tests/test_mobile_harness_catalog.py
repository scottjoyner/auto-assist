import json
import time
import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from assistx import mobile_agent_routes as mobile
from assistx.mobile_harness_targets import resolve_mobile_harness_target
from test_mobile_harness_targets import projection, SECRET, INKLING, XWING

PATH = "/api/v1/agent/harness-targets"
HEADERS = {"Tailscale-User-Login": "operator@example.invalid"}

@pytest.fixture
def setup(monkeypatch, tmp_path):
    monkeypatch.setenv("ASSISTX_FLEET_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("TRUSTED_AUTH_HEADER", "Tailscale-User-Login")
    monkeypatch.setenv("KIPNERTER_TAILNET_ALLOWED_LOGINS", "operator@example.invalid,other@example.invalid")
    monkeypatch.setenv("KIPNERTER_HARNESS_ALLOWED_LOGINS", "operator@example.invalid")
    monkeypatch.setenv("KIPNERTER_EVIDENCE_PROXY_PEERS", "127.0.0.1")
    monkeypatch.setenv("KIPNERTER_MOBILE_HARNESS_CATALOG", "1")
    monkeypatch.setattr(mobile, "_configured_mobile_handle_secret", lambda: SECRET)
    p = projection(INKLING, XWING)
    p["schema_version"] = "2"
    calls = []
    def read():
        calls.append(1)
        return p
    monkeypatch.setattr(mobile, "_current_runtime_projection", read)
    app = FastAPI()
    router = APIRouter()
    mobile.register_mobile_agent_routes(router, lambda *_: "legacy")
    app.include_router(router)
    return app, p, calls

def _peer_client(app, peer):
    # The pinned Starlette version has no TestClient(client=...) argument.
    # Set the ASGI transport peer directly, not a spoofable request header.
    async def with_peer(scope, receive, send):
        if scope["type"] == "http":
            scope = {**scope, "client": (peer, 12345)}
        await app(scope, receive, send)
    return TestClient(with_peer)


def get(app, headers=HEADERS, peer="127.0.0.1"):
    return _peer_client(app, peer).get(PATH, headers=headers)

def test_exact_hosts_account_bound_and_no_internal_coordinates(setup):
    app, p, calls = setup
    response = get(app)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    data = response.json()
    assert data["account_id"] == mobile._account_id("operator@example.invalid")
    assert data["source"] == "assistx-core-harness-candidates"
    assert data["generated_at_ms"] == p["generated_at_ms"]
    assert data["expires_at_ms"] == p["expires_at_ms"]
    a, b = data["targets"]
    assert a["model_handle"] == b["model_handle"]
    assert a["target_handle"] != b["target_handle"]
    assert {a["host_label"], b["host_label"]} == {"X1-370", "X-Wing"}
    assert all(row["state"] == "candidate" for row in (a,b))
    assert all(set(row) == {"model_handle","target_handle","profile","state","host_label","display_name"} for row in (a,b))
    assert resolve_mobile_harness_target(p, model_handle=b["model_handle"], target_handle=b["target_handle"], handle_secret=SECRET).endpoint.alias == XWING
    assert not any(s in json.dumps(data) for s in ("private-", "instance-local", "sha256:", "operator@example.invalid", "agent_ready"))
    assert calls == [1]

@pytest.mark.parametrize("headers,peer", [
    ({}, "127.0.0.1"),
    ({"Tailscale-User-Login":"other@example.invalid"}, "127.0.0.1"),
    ({"Tailscale-User-Login":"unknown@example.invalid"}, "127.0.0.1"),
    (HEADERS, "192.0.2.10"),
    ({**HEADERS,"X-Forwarded-For":"127.0.0.1"}, "192.0.2.10"),
])
def test_denied_before_projection(setup, headers, peer):
    app, _, calls = setup
    response = get(app, headers, peer)
    assert response.status_code == 403
    assert response.headers["cache-control"] == "private, no-store"
    assert calls == []

def test_disabled_before_projection(setup, monkeypatch):
    app, _, calls = setup
    monkeypatch.delenv("KIPNERTER_MOBILE_HARNESS_CATALOG")
    assert get(app).status_code == 404
    assert not calls

@pytest.mark.parametrize("field,value", [("schema_version","1"),("expires_at_ms",1),("generation",False)])
def test_bad_projection_never_advertised(setup, field, value):
    app, p, _ = setup
    p[field] = value
    r = get(app)
    assert r.status_code == 503
    assert r.headers["cache-control"] == "private, no-store"
    assert "targets" not in r.json()

def test_revocation_before_publication(setup, monkeypatch):
    app, p, _ = setup
    def read():
        monkeypatch.setenv("KIPNERTER_HARNESS_ALLOWED_LOGINS", "")
        return p
    monkeypatch.setattr(mobile, "_current_runtime_projection", read)
    assert get(app).status_code == 403

def test_projection_error_not_leaked(setup, monkeypatch):
    app, _, _ = setup
    def read():
        raise RuntimeError("private route credential")
    monkeypatch.setattr(mobile, "_current_runtime_projection", read)
    r = get(app)
    assert r.status_code == 503
    assert "credential" not in r.text

def test_no_eligible_targets_is_not_ready(setup):
    app, p, _ = setup
    p["providers"].clear()
    r = get(app)
    assert r.status_code == 200
    assert r.json()["targets"] == []

def test_strata_targets_have_distinct_host_labels_and_no_internal_identity(setup):
    app, p, _ = setup
    aliases = ("local/qwen4-35b-a3b-strata", "local/qwen4-35b-a3b-strata-compact", "local/xwing-qwen4-35b-a3b-strata-compact")
    p["providers"] = projection(*aliases)["providers"]
    result = get(app)
    assert result.status_code == 200
    rows = result.json()["targets"]
    assert len(rows) == 3
    assert {(r["display_name"], r["host_label"]) for r in rows} == {("Qwen4 35B Strata Balanced", "X1-370"), ("Qwen4 35B Strata Compact", "X1-370"), ("Qwen4 35B Strata Compact", "X-Wing")}
    assert len({r["target_handle"] for r in rows}) == 3
    assert all(r["state"] == "candidate" for r in rows)
    assert "strata/qwen4" not in result.text
