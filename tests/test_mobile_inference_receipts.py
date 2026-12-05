import pytest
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

from assistx import mobile_inference_receipts as receipts

CID = "kmr:" + "a"*32
MODEL = "model:v1:" + "b"*32
ACCOUNT = mobile._account_id("owner@example.com")
OTHER = mobile._account_id("other@example.com")


def completion():
    return {"choices":[{"finish_reason":"stop","message":{"role":"assistant","content":"private answer"}}],
            "usage":{"prompt_tokens":8,"completion_tokens":2,"total_tokens":10}}


def test_provider_usage_is_bounded_and_consistent():
    assert receipts.reported_usage(completion()) == {"prompt_tokens":8,"completion_tokens":2,"total_tokens":10}
    for bad in [True, -1, 1000000001, "8"]:
        data = completion()
        data["usage"]["prompt_tokens"] = bad
        assert receipts.reported_usage(data) is None
    data = completion()
    data["usage"]["total_tokens"] = 99
    assert receipts.reported_usage(data) is None


def test_start_and_finish_write_only_metadata(monkeypatch):
    writes = []
    monkeypatch.setattr(receipts, "_write", lambda query, params: writes.append((query,params)))
    receipts.start(CID,ACCOUNT,MODEL)
    assert receipts.finish(CID,ACCOUNT,completion()) == "completed"
    assert writes[0][1]["cid"] == writes[1][1]["cid"] == CID
    assert writes[1][1]["total"] == 10
    assert "private answer" not in str(writes)
    assert "mobile_owner:$account" in writes[1][0]
    assert receipts.finish(CID,ACCOUNT) == "unconfirmed"
    assert writes[-1][1]["total"] is None


def test_malformed_completion_not_reported_completed(monkeypatch):
    monkeypatch.setattr(receipts, "_write", lambda *_: None)
    data = completion()
    data["choices"][0]["message"]["tool_calls"] = []
    assert receipts.finish(CID,ACCOUNT,data) == "unconfirmed"


def rows():
    return [{"model_handle":MODEL,"event_type":"mobile.inference.started","ts_ms":100},
            {"model_handle":MODEL,"event_type":"mobile.inference.completed","ts_ms":200,
             "prompt_tokens":8,"completion_tokens":2,"total_tokens":10,"private":"secret"}]


def test_projection_does_not_leak_payload():
    result = receipts.project_receipt(rows(),CID,ACCOUNT)
    assert result["state"] == "completed" and result["usage"]["total_tokens"] == 10
    assert result["account_id"] == ACCOUNT
    assert "secret" not in str(result)
    assert receipts.project_receipt(rows()[:1],CID,ACCOUNT)["state"] == "started"
    with pytest.raises(ValueError):
        receipts.project_receipt(rows()+[rows()[1]],CID,ACCOUNT)
    with pytest.raises(ValueError):
        receipts.project_receipt(rows()[1:],CID,ACCOUNT)


def test_scoped_endpoint(monkeypatch):
    monkeypatch.setenv("KIPNERTER_GATEWAY_TRACE_SURFACE","1")
    monkeypatch.setenv("KIPNERTER_MOBILE_GRAPH_RECEIPTS","1")
    monkeypatch.setenv("KIPNERTER_EVIDENCE_PROXY_PEERS", "127.0.0.1")
    monkeypatch.setenv("TRUSTED_AUTH_HEADER","Tailscale-User-Login")
    monkeypatch.setenv("KIPNERTER_TAILNET_ALLOWED_LOGINS","owner@example.com,other@example.com")
    calls = []
    def read(cid,account):
        calls.append((cid,account))
        return receipts.project_receipt(rows(),cid,account) if account == ACCOUNT else None
    monkeypatch.setattr(receipts,"read",read)
    app = FastAPI()
    router = APIRouter()
    mobile.register_mobile_agent_routes(router,lambda *_:"legacy")
    app.include_router(router)
    client = _proxy_client(app)
    url = "/api/v1/model/inference-receipt"
    assert client.get(url,params={"request_id":CID}).status_code == 403
    assert client.get(url,params={"request_id":"bad"},headers={"Tailscale-User-Login":"owner@example.com"}).status_code == 422
    assert not calls
    assert client.get(url,params={"request_id":CID},headers={"Tailscale-User-Login":"other@example.com"}).status_code == 404
    response = client.get(url,params={"request_id":CID},headers={"Tailscale-User-Login":"owner@example.com"})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    assert response.json()["request_id"] == CID
    assert calls == [(CID,OTHER),(CID,ACCOUNT)]
    monkeypatch.setenv("KIPNERTER_GATEWAY_TRACE_SURFACE","0")
    denied = client.get(url,params={"request_id":CID},headers={"Tailscale-User-Login":"owner@example.com"})
    assert denied.status_code == 404 and denied.headers["cache-control"] == "private, no-store"
    assert calls == [(CID,OTHER),(CID,ACCOUNT)]


def test_chat_dispatch_and_receipt_share_id(monkeypatch):
    monkeypatch.setenv("KIPNERTER_GATEWAY_TRACE_SURFACE","1")
    monkeypatch.setenv("KIPNERTER_MOBILE_GRAPH_RECEIPTS","1")
    monkeypatch.setenv("KIPNERTER_EVIDENCE_PROXY_PEERS", "127.0.0.1")
    monkeypatch.setenv("TRUSTED_AUTH_HEADER","Tailscale-User-Login")
    monkeypatch.setenv("KIPNERTER_TAILNET_ALLOWED_LOGINS","owner@example.com")
    monkeypatch.setattr(mobile,"_current_runtime_projection",lambda:{})
    monkeypatch.setattr(mobile,"_resolve_mobile_model_handle",lambda *_:{"artifact_fingerprint":"sha256:fixture"})
    monkeypatch.setattr(mobile,"_mobile_router_config",lambda:("http://router:8088","fixture"))
    order = []
    def start(cid,account,model):
        order.append(("start",cid,account,model))
    def finish(cid,account,payload):
        order.append(("finish",cid,account,receipts.reported_usage(payload)))
        return "completed"
    monkeypatch.setattr(receipts,"start",start)
    monkeypatch.setattr(receipts,"finish",finish)
    class Response:
        status_code = 200
        def json(self):
            return completion()
    class Client:
        def __init__(self,*args,**kwargs):
            pass
        async def post(self,url,*,headers,json):
            order.append(("dispatch",json["metadata"]["assistx_mobile_request_id"]))
            return Response()
        async def aclose(self):
            pass
    monkeypatch.setattr(mobile.httpx,"AsyncClient",Client)
    app = FastAPI()
    router = APIRouter()
    mobile.register_mobile_agent_routes(router,lambda *_:"legacy")
    app.include_router(router)
    client = _proxy_client(app)
    url = "/api/v1/model/chat/completions"
    payload = {"model_handle":MODEL,"messages":[{"role":"user","content":"private prompt"}],"stream":False}
    headers = {"Tailscale-User-Login":"owner@example.com"}
    result = client.post(url,json=payload,headers=headers)
    assert result.status_code == 200
    cid = result.headers["x-kipnerter-model-request-id"]
    assert result.headers["x-kipnerter-trace-receipt"] == "completed"
    assert order == [("start",cid,ACCOUNT,MODEL),("dispatch",cid),
                     ("finish",cid,ACCOUNT,{"prompt_tokens":8,"completion_tokens":2,"total_tokens":10})]
    order.clear()
    def fail(*_):
        raise RuntimeError("graph unavailable")
    monkeypatch.setattr(receipts,"start",fail)
    result = client.post(url,json=payload,headers=headers)
    assert result.status_code == 503
    assert not order
    monkeypatch.setattr(receipts,"start",start)
    monkeypatch.setattr(receipts,"finish",fail)
    result = client.post(url,json=payload,headers=headers)
    assert result.status_code == 200
    assert result.headers["x-kipnerter-trace-receipt"] == "unavailable"
    assert result.json()["choices"][0]["message"]["content"] == "private answer"

    # A switch disabled during the durable start must prevent dispatch.
    order.clear()
    def revoke_during_start(cid,account,model):
        start(cid,account,model)
        monkeypatch.setenv("KIPNERTER_GATEWAY_TRACE_SURFACE","0")
    monkeypatch.setattr(receipts,"start",revoke_during_start)
    monkeypatch.setattr(receipts,"finish",finish)
    result=client.post(url,json=payload,headers=headers)
    assert result.status_code==404
    assert [item[0] for item in order]==["start","finish"]
    assert order[-1][-1] is None

    # A completed response after a revocation is recorded, but not delivered.
    order.clear()
    monkeypatch.setenv("KIPNERTER_GATEWAY_TRACE_SURFACE","1")
    monkeypatch.setattr(receipts,"start",start)
    async def revoke_during_dispatch(self,url,*,headers,json):
        order.append(("dispatch",json["metadata"]["assistx_mobile_request_id"]))
        monkeypatch.setenv("KIPNERTER_TAILNET_ALLOWED_LOGINS","different@example.com")
        return Response()
    monkeypatch.setattr(Client,"post",revoke_during_dispatch)
    result=client.post(url,json=payload,headers=headers)
    assert result.status_code==403
    assert [item[0] for item in order]==["start","dispatch","finish"]
    assert "private answer" not in result.text


def attribution():
    return {"schema_version":1,"source":"router_observed_direct_completion","hardware_attested":False,
            "mobile_request_id":CID,"requested_model_handle":MODEL,
            "router_request_id":"12345678-1234-1234-1234-123456789abc",
            "provider_id":"provider-1","node_id":"node-1","runtime_instance_id":"runtime-1",
            "model_instance_id":"instance-1","provider_model":"fixture-model",
            "artifact_fingerprint":"sha256:fixture","latency_ms":120,"private":"omit"}


def test_attribution_is_exact_and_bounded(monkeypatch):
    import json
    raw = attribution()
    safe = receipts.validated_attribution(raw,CID,MODEL,"sha256:fixture")
    assert safe["node_id"] == "node-1" and "private" not in safe
    assert receipts.validated_attribution(raw,CID,MODEL,"sha256:other") is None
    assert receipts.validated_attribution(raw,"kmr:"+"c"*32,MODEL) is None
    assert receipts.validated_attribution({**raw,"hardware_attested":True},CID,MODEL) is None
    assert receipts.validated_attribution({**raw,"node_id":"x"*257},CID,MODEL) is None
    writes = []
    monkeypatch.setattr(receipts,"_write",lambda q,p:writes.append(p))
    assert receipts.finish(CID,ACCOUNT,completion(),attribution=safe) == "completed"
    record = rows()
    record[-1]["attribution"] = writes[0]["attribution"]
    result = receipts.project_receipt(record,CID,ACCOUNT)
    assert result["execution_attribution"] == safe
    record[-1]["attribution"] = json.dumps({**safe,"mobile_request_id":"kmr:"+"c"*32})
    assert receipts.project_receipt(record,CID,ACCOUNT)["execution_attribution"] is None
    assert receipts.project_receipt(rows(),CID,ACCOUNT)["execution_attribution"] is None
