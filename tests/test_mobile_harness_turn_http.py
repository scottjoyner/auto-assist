import json

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from test_mobile_harness_turns import OWNER, SECRET, Store, fixture

from assistx import mobile_agent_routes as mobile

PATH = "/api/v1/agent/harness-turns"
HEADERS = {"Tailscale-User-Login": OWNER["owner_subject"]}

class HTTPStore(Store):
    def close(self):
        pass

@pytest.fixture
def configured(monkeypatch, tmp_path):
    monkeypatch.setenv("ASSISTX_FLEET_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("TRUSTED_AUTH_HEADER", "Tailscale-User-Login")
    monkeypatch.setenv("KIPNERTER_TAILNET_ALLOWED_LOGINS", OWNER["owner_subject"])
    monkeypatch.setenv("KIPNERTER_HARNESS_ALLOWED_LOGINS", OWNER["owner_subject"])
    monkeypatch.setenv("KIPNERTER_EVIDENCE_PROXY_PEERS", "127.0.0.1")
    monkeypatch.setenv("ASSISTX_REQUIRE_OWNER_BINDING", "true")
    monkeypatch.setenv("KIPNERTER_MOBILE_HARNESS_TURNS", "1")
    monkeypatch.setenv("FLEET_EXECUTOR_AGENT_ID", "fleet-executor")
    monkeypatch.setattr(mobile, "_configured_mobile_handle_secret", lambda: SECRET)
    p, wire = fixture()
    monkeypatch.setattr(mobile, "_current_runtime_projection", lambda: p)
    store = HTTPStore()
    def app(existing_owner=None):
        a=FastAPI()
        if existing_owner is not None:
            @a.middleware("http")
            async def inject_existing(request, call_next):
                request.scope.setdefault("state", {})["verified_owner"] = existing_owner
                return await call_next(request)
        router=APIRouter()
        mobile.register_mobile_agent_routes(router, lambda *_:"legacy", fleet_evidence_factory=lambda:store)
        a.include_router(router)
        return a
    return app, wire, store

def _peer_client(app, peer):
    # The pinned Starlette version has no TestClient(client=...) argument.
    # Set the ASGI transport peer directly, not a spoofable request header.
    async def with_peer(scope, receive, send):
        if scope["type"] == "http":
            scope = {**scope, "client": (peer, 12345)}
        await app(scope, receive, send)
    return TestClient(with_peer)


def client(app, existing_owner=None, peer="127.0.0.1"):
    return _peer_client(app(existing_owner), peer)

def test_submit_observe_idempotent(configured):
    app, wire, store=configured
    c=client(app)
    first=c.post(PATH,json=wire,headers=HEADERS)
    assert first.status_code==202, first.text
    assert first.json()["state"]=="queued"
    assert first.headers["cache-control"]=="private, no-store"
    assert c.get(PATH+"/"+wire["turn_id"],headers=HEADERS).json()==first.json()
    assert c.post(PATH,json=wire,headers=HEADERS).json()==first.json()
    assert store.writes==1
    assert c.post(PATH,json={**wire,"conversation_id":"f"*32},headers=HEADERS).status_code==409

def test_owner_and_peer_required(configured):
    app, wire, store=configured
    assert client(app,peer="192.0.2.1").post(PATH,json=wire,headers=HEADERS).status_code==403
    assert client(app).post(PATH,json=wire).status_code==403
    assert client(app).post(PATH,json=wire,headers={"Tailscale-User-Login":"unlisted@example.invalid"}).status_code==403
    conflicting_owner={**OWNER,"owner_subject":"other@example.invalid","authenticated":True}
    conflict=client(app,existing_owner=conflicting_owner).post(PATH,json=wire,headers=HEADERS)
    assert conflict.status_code==403
    assert store.writes==0


def test_validated_tailnet_identity_establishes_owner_principal(configured):
    app, wire, store=configured
    response=client(app).post(PATH,json=wire,headers=HEADERS)
    assert response.status_code==202, response.text
    task=next(iter(store.rows.values()))
    assert task["owner_issuer"]=="tailscale"
    assert task["owner_subject"]==OWNER["owner_subject"]
    assert store.writes==1

def test_disabled(configured,monkeypatch):
    app,wire,store=configured
    monkeypatch.delenv("KIPNERTER_MOBILE_HARNESS_TURNS")
    assert client(app).post(PATH,json=wire,headers=HEADERS).status_code==404
    assert store.writes==0

def test_malformed_or_oversized(configured):
    app,wire,store=configured
    c=client(app)
    assert c.post(PATH,content='{"turn_id":"a","turn_id":"b"}',headers=HEADERS).status_code==422
    assert c.post(PATH,content="x"*65537,headers=HEADERS).status_code==413
    assert c.post(PATH,json={**wire,"owner_subject":"spoof"},headers=HEADERS).status_code==422
    assert store.writes==0

def test_ambiguous_ack_observe(configured):
    app,wire,store=configured
    c=client(app)
    store.ambiguous=True
    assert c.post(PATH,json=wire,headers=HEADERS).status_code==503
    assert c.get(PATH+"/"+wire["turn_id"],headers=HEADERS).json()["state"]=="queued"
    assert store.writes==1
