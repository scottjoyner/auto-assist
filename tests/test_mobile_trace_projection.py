from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from assistx import mobile_agent_routes as mobile


def _proxy_client(app):
    # Compatible with the pinned Starlette TestClient as well as newer builds.
    # Set the actual ASGI peer, not a caller-controlled forwarding header.
    async def trusted_peer(scope, receive, send):
        if scope["type"] == "http":
            scope = {**scope, "client": ("127.0.0.1", 50000)}
        await app(scope, receive, send)
    return TestClient(trusted_peer)

from assistx import mobile_trace_projection as traces


def client(monkeypatch):
    monkeypatch.setenv("KIPNERTER_GATEWAY_TRACE_SURFACE", "1")
    monkeypatch.setenv("KIPNERTER_EVIDENCE_PROXY_PEERS", "127.0.0.1")
    monkeypatch.setenv("TRUSTED_AUTH_HEADER", "Tailscale-User-Login")
    monkeypatch.setenv("KIPNERTER_TAILNET_ALLOWED_LOGINS", "operator@example.com,chat@example.com")
    monkeypatch.setenv("KIPNERTER_TRACE_OPERATOR_LOGINS", "operator@example.com")
    app = FastAPI()
    router = APIRouter()
    mobile.register_mobile_agent_routes(router, lambda *_: "legacy")
    app.include_router(router)
    return _proxy_client(app)


OPERATOR = {"Tailscale-User-Login": "operator@example.com"}


def test_scope_and_projection(monkeypatch):
    c = client(monkeypatch)
    calls = []
    def read(account):
        calls.append(account)
        return traces.project_index({"traces": [
            {"correlation_id": "run1", "outcome": "completed", "events": 0,
             "duration_ms": True, "last_ts_ms": 100, "payload": "secret"},
            {"correlation_id": "run1", "outcome": "open"},
            {"correlation_id": "bad id", "outcome": "open"},
        ]}, account)
    monkeypatch.setattr(traces, "read_index", read)
    assert c.get("/api/v1/traces").status_code == 403
    assert c.get("/api/v1/traces", headers={"Tailscale-User-Login": "chat@example.com"}).status_code == 403
    assert not calls
    result = c.get("/api/v1/traces", headers=OPERATOR)
    assert result.status_code == 200
    assert result.headers["cache-control"] == "private, no-store"
    body = result.json()
    assert body["scope"] == "fleet_operator"
    assert body["account_id"] == mobile._account_id("operator@example.com")
    assert body["traces"] == [{"correlation_id":"run1","outcome":"completed",
                              "events":0,"duration_ms":None,"last_ts_ms":100}]
    assert "secret" not in result.text


def test_revoked_before_publication(monkeypatch):
    c = client(monkeypatch)
    def read(account):
        monkeypatch.delenv("KIPNERTER_TRACE_OPERATOR_LOGINS")
        return traces.project_index({"traces":[]}, account)
    monkeypatch.setattr(traces, "read_index", read)
    assert c.get("/api/v1/traces", headers=OPERATOR).status_code == 403


def test_timeline_limits_and_validation(monkeypatch):
    c = client(monkeypatch)
    calls = []
    def read(cid, account):
        calls.append(cid)
        return {"schema_version":1,"source":"assistx_trace_index","scope":"fleet_operator",
                "account_id":account,"correlation_id":cid,"truncated":False,"events":[]}
    monkeypatch.setattr(traces, "read_timeline", read)
    assert c.get("/api/v1/traces/timeline", params={"correlation_id":"bad id"}, headers=OPERATOR).status_code == 422
    assert not calls
    result = c.get("/api/v1/traces/timeline", params={"correlation_id":"run:1"}, headers=OPERATOR)
    assert result.status_code == 200
    assert result.json()["correlation_id"] == "run:1"
    assert calls == ["run:1"]
    rows = traces.project_events([{"ts_ms": 1, "event_type":"task.completed", "payload":"private"}]*101)
    assert len(rows) == 100
    assert set(rows[0]) == {"ts_ms","event_type"}


def test_source_failure_is_generic(monkeypatch):
    c = client(monkeypatch)
    def read(_):
        raise RuntimeError("private database detail")
    monkeypatch.setattr(traces, "read_index", read)
    result = c.get("/api/v1/traces", headers=OPERATOR)
    assert result.status_code == 503
    assert "private database detail" not in result.text


def test_agent_round_projection_only_exposes_recorded_metadata():
    base={"ts_ms":100,"source":"model_specific_agent_loop","agent_profile":"qwen",
          "agent_round":2,"model_handle":"exact-handle","payload":"private"}
    inference={**base,"event_type":"agentloop.inference.received","prompt_tokens":0,
               "completion_tokens":7,"total_tokens":7,"usage_source":"provider_reported"}
    tool={**base,"event_type":"agentloop.tool.received","tool":"knowledge.read"}
    rows=traces.project_events([inference,tool])
    assert rows[0]["agent_loop"]["usage"]["prompt_tokens"]==0
    assert rows[0]["agent_loop"]["usage"]["total_tokens"]==7
    assert rows[1]["agent_loop"]["tool"]=="knowledge.read"
    assert "private" not in str(rows)
    invalid={**inference,"total_tokens":100}
    assert "usage" not in traces.project_events([invalid])[0]["agent_loop"]
    assert "agent_loop" not in traces.project_events([{**inference,"source":"unrelated"}])[0]
    assert "agent_loop" not in traces.project_events([{**inference,"agent_profile":[]}])[0]
    assert "agent_loop" not in traces.project_events([{**tool,"tool":"shell.exec"}])[0]


def test_trace_switch_is_closed_by_default_and_rechecked(monkeypatch):
    c = client(monkeypatch)
    monkeypatch.delenv("KIPNERTER_GATEWAY_TRACE_SURFACE")
    calls = []
    def read(account):
        calls.append(account)
        monkeypatch.setenv("KIPNERTER_GATEWAY_TRACE_SURFACE","0")
        return traces.project_index({"traces":[]},account)
    monkeypatch.setattr(traces,"read_index",read)
    response=c.get("/api/v1/traces",headers=OPERATOR)
    assert response.status_code == 404
    assert response.headers["cache-control"] == "private, no-store"
    assert not calls
    monkeypatch.setenv("KIPNERTER_GATEWAY_TRACE_SURFACE","1")
    assert c.get("/api/v1/traces",headers=OPERATOR).status_code == 404
    assert len(calls)==1


def test_consolidated_trace_routes_require_real_proxy_peer(monkeypatch):
    c = client(monkeypatch)
    calls = []
    def read(account):
        calls.append(account)
        return traces.project_index({"traces":[]},account)
    monkeypatch.setattr(traces,"read_index",read)
    monkeypatch.setenv("KIPNERTER_EVIDENCE_PROXY_PEERS","127.0.0.2")
    response=c.get("/api/v1/traces",headers={
        **OPERATOR, "X-Forwarded-For":"127.0.0.2"})
    assert response.status_code==403
    assert response.headers["cache-control"]=="private, no-store"
    assert not calls
    monkeypatch.setenv("KIPNERTER_EVIDENCE_PROXY_PEERS","127.0.0.1")
    assert c.get("/api/v1/traces",headers=OPERATOR).status_code==200
    assert len(calls)==1


def test_core_macbook_text_profile_projects_without_vision_or_payload_claims():
    row = {"ts_ms": 100, "source": "model_specific_agent_loop",
           "event_type": "agentloop.inference.received", "agent_profile": "omni_text",
           "agent_round": 1, "model_handle": "exact-macbook-instance",
           "prompt_tokens": 8, "completion_tokens": 2, "total_tokens": 10,
           "usage_source": "provider_reported", "payload": "private", "hardware_attested": True}
    event = traces.project_events([row])[0]
    assert event["agent_loop"] == {
        "profile": "omni_text", "round": 1, "model_handle": "exact-macbook-instance",
        "usage": {"prompt_tokens": 8, "completion_tokens": 2, "total_tokens": 10},
        "usage_source": "provider_reported"}
    assert set(event) == {"ts_ms", "event_type", "agent_loop"}
    assert "agent_loop" not in traces.project_events([{**row, "agent_profile": "invented"}])[0]
