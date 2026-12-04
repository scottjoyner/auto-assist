"""Staging-only ASGI contract with synthetic independently verified scope."""
import pytest
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.testclient import TestClient
from assistx import mobile_agent_routes as mobile
from assistx.neo4j_client import Neo4jClient
from test_owner_authority_contract import MemoryStore
from test_mobile_runtime_catalog import _projection

A="a@example.invalid"; B="b@example.invalid"
RID="kmr:"+"c"*32
PATH="/api/v1/model/requests"

@pytest.fixture
def staged(monkeypatch):
    import assistx.neo4j_client as m
    monkeypatch.setenv("KIPNERTER_MOBILE_STAGING_ENABLED","true")
    monkeypatch.setenv("ASSISTX_REQUIRE_OWNER_BINDING","true")
    monkeypatch.setenv("KIPNERTER_EVIDENCE_PROXY_PEERS","127.0.0.1")
    monkeypatch.setenv("TRUSTED_AUTH_HEADER","Tailscale-User-Login")
    monkeypatch.setenv("KIPNERTER_TAILNET_ALLOWED_LOGINS",A+","+B)
    monkeypatch.setenv("KIPNERTER_MOBILE_MODEL_HANDLE_SECRET","synthetic-only")
    projection=_projection();projection["expires_at_ms"]=9_999_999_999_999
    monkeypatch.setattr(mobile,"_current_runtime_projection",lambda:projection)
    notices=[];monkeypatch.setattr(m,"notify_task_created",lambda **kw:notices.append(kw))
    store=MemoryStore();neo=Neo4jClient.__new__(Neo4jClient);neo._session=store.session
    app=FastAPI();router=APIRouter()
    def basic(*args):return A
    mobile.register_mobile_agent_routes(router,basic,fleet_evidence_factory=lambda:neo)
    app.include_router(router)
    def client(owner=A,peer="127.0.0.1"):
        async def verified(scope,receive,send):
            if scope["type"]=="http":
                scope={**scope,"client":(peer,50000)}
                if owner is not None:
                    scope["state"]={**scope.get("state",{}),"verified_owner":{"authenticated":True,"owner_issuer":"synthetic-idp","owner_subject":owner}}
            await app(scope,receive,send)
        return TestClient(verified)
    payload={"request_id":RID,"model_handle":mobile._mobile_model_handle(projection["providers"][0]["models"][0]),"messages":[{"role":"user","content":"synthetic private text"}],"max_tokens":32,"stream":False}
    return client,payload,store,notices

def test_staged_create_replay_conflict_and_owner_isolation(staged):
    client,payload,store,notices=staged;c=client();headers={"Tailscale-User-Login":A}
    r=c.post(PATH,json=payload,headers=headers)
    assert r.status_code==202,r.text
    assert r.json()=={"schema_version":1,"request_id":RID,"state":"staged","completion_verified":False,"execution_authorized":False}
    assert r.headers["cache-control"]=="no-store"
    assert c.post(PATH,json=payload,headers=headers).status_code==202
    assert c.post(PATH,json={**payload,"max_tokens":33},headers=headers).status_code==409
    assert store.writes==1 and notices==[]
    assert c.get(PATH+"/"+RID,headers=headers).json()==r.json()
    assert client(B).get(PATH+"/"+RID,headers={"Tailscale-User-Login":B}).status_code==404
    assert client(B).post(PATH,json=payload,headers={"Tailscale-User-Login":B}).status_code==202
    assert store.writes==2 and notices==[]
    for row in store.rows.values():row["status"]="DONE"
    assert c.get(PATH+"/"+RID,headers=headers).json()["state"]=="completion_unverified"
    assert c.get(PATH+"/"+RID,headers=headers).json()["completion_verified"] is False

@pytest.mark.parametrize("case,code",[("disabled",503),("strict_disabled",503),("missing_owner",403),("wrong_owner",403),("wrong_peer",403),("basic",403),("stream",409),("unknown_field",422)])
def test_staging_fails_closed(staged,monkeypatch,case,code):
    client,payload,store,notices=staged;headers={"Tailscale-User-Login":A};c=client()
    if case=="disabled":monkeypatch.delenv("KIPNERTER_MOBILE_STAGING_ENABLED")
    if case=="strict_disabled":monkeypatch.setenv("ASSISTX_REQUIRE_OWNER_BINDING","false")
    if case=="missing_owner":c=client(None)
    if case=="wrong_owner":c=client(B)
    if case=="wrong_peer":c=client(peer="127.0.0.2")
    if case=="basic":headers={}
    if case=="stream":payload["stream"]=True
    if case=="unknown_field":payload["owner_subject"]=B
    assert c.post(PATH,json=payload,headers=headers).status_code==code
    assert store.writes==0 and notices==[]
