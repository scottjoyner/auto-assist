from concurrent.futures import ThreadPoolExecutor
import threading
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.testclient import TestClient
import pytest

from assistx.mobile_agent_routes import register_mobile_agent_routes
from assistx.lfm3_standard_agent import run_standard_agent

HEADER = {"Tailscale-User-Login": "operator@example.test"}
PATH = "/api/v1/agent/standard/responses"
CAPS = "/api/v1/agent/standard/capabilities"


def app(runner=None, ready=None):
    a = FastAPI()
    router = APIRouter()
    def auth(request, credentials):
        raise HTTPException(401)
    register_mobile_agent_routes(router, auth, standard_runner=runner, standard_ready=ready)
    a.include_router(router)
    return a


def reply(query):
    return run_standard_agent(query, lambda *_: '{"answer":"Hello!"}', {})


@pytest.fixture(autouse=True)
def config(monkeypatch):
    monkeypatch.setenv("TRUSTED_AUTH_HEADER", "Tailscale-User-Login")
    monkeypatch.setenv("KIPNERTER_TAILNET_ALLOWED_LOGINS", "operator@example.test,other@example.test")
    monkeypatch.setenv("KIPNERTER_STANDARD_AGENT_ALLOWED_LOGINS", "operator@example.test")
    monkeypatch.setenv("KIPNERTER_STANDARD_AGENT_CANARY", "1")


def test_default_registration_cannot_execute():
    c = TestClient(app())
    assert c.get(CAPS, headers=HEADER).json()["available"] is False
    assert c.post(PATH, headers=HEADER, json={"query":"Hi"}).status_code == 503


def test_explicitly_disabled(monkeypatch):
    monkeypatch.delenv("KIPNERTER_STANDARD_AGENT_CANARY")
    c = TestClient(app(lambda _: pytest.fail("must not execute")))
    assert c.get(CAPS, headers=HEADER).json()["available"] is False
    assert c.post(PATH, headers=HEADER, json={"query":"Hi"}).status_code == 503


def test_unauthorized_and_separate_allowlist():
    c = TestClient(app(lambda _: pytest.fail("must not execute")))
    assert c.post(PATH, json={"query":"Hi"}).status_code == 401
    assert c.post(PATH, headers={"Tailscale-User-Login":"other@example.test"}, json={"query":"Hi"}).status_code == 403
    assert c.get(CAPS, headers={"Tailscale-User-Login":"other@example.test"}).status_code == 403


def test_enabled_response():
    c = TestClient(app(reply))
    assert c.get(CAPS, headers=HEADER).json()["available"] is True
    r = c.post(PATH, headers=HEADER, json={"query":"Hi"})
    assert r.status_code == 200
    assert r.json()["answer"] == "Hello!"
    assert r.json()["verification"]["status"] == "not_checked"
    assert r.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("body", [{"query":"Hi","url":"http://elsewhere"},
                                  {"query":"Hi","tools":["shell"]},
                                  {"query":"Hi","max_tools":999},
                                  {"query":" "}, {"query":"x"*3001}])
def test_client_cannot_override_policy(body):
    c = TestClient(app(lambda _: pytest.fail("must not execute")))
    assert c.post(PATH, headers=HEADER, json=body).status_code == 422


@pytest.mark.parametrize("alter", [
    {"reasoning":"secret"}, {"answer":"<think>secret</think>"},
    {"metrics":{"duration_ms":1,"model_calls":1,"tool_calls":2}},
    {"verification":{"status":"verified","scope":None,"reason":None}},
])
def test_invalid_runner_response_fails_closed(alter):
    c = TestClient(app(lambda q: {**reply(q), **alter}))
    r = c.post(PATH, headers=HEADER, json={"query":"Hi"})
    assert r.status_code == 502
    assert "secret" not in r.text


def test_runner_exception_not_exposed():
    def fail(_): raise RuntimeError("secret endpoint")
    r = TestClient(app(fail)).post(PATH, headers=HEADER, json={"query":"Hi"})
    assert r.status_code == 502
    assert "secret" not in r.text


def test_busy_does_not_dispatch_twice():
    entered, release = threading.Event(), threading.Event()
    def slow(q):
        entered.set()
        assert release.wait(5)
        return reply(q)
    c = TestClient(app(slow))
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(c.post, PATH, headers=HEADER, json={"query":"first"})
        try:
            assert entered.wait(5)
            assert c.post(PATH, headers=HEADER, json={"query":"second"}).status_code == 429
        finally:
            release.set()
        assert future.result(timeout=5).status_code == 200


def _canonical_schema(value):
    """Pydantic versions emit singleton Literal as either enum or const.
    Normalize only that equivalent JSON Schema keyword, leaving all constraints,
    types, required fields, and other enums subject to strict equality.
    """
    if isinstance(value,list):
        return [_canonical_schema(item) for item in value]
    if not isinstance(value,dict):
        return value
    normalized={key:_canonical_schema(item) for key,item in value.items()}
    values=normalized.get("enum")
    if isinstance(values,list) and len(values)==1:
        if "const" not in normalized:
            normalized["const"]=normalized.pop("enum")[0]
        elif type(normalized["const"]) is type(values[0]) and normalized["const"] == values[0]:
            # Some generators emit both equivalent assertions.
            normalized.pop("enum")
    return normalized


def test_singleton_literal_normalization_does_not_hide_contract_drift():
    assert _canonical_schema({"type":"string","enum":["a"]}) == _canonical_schema({"type":"string","const":"a"})
    assert _canonical_schema({"type":"string","enum":["a","b"]}) != _canonical_schema({"type":"string","const":"a"})
    assert _canonical_schema({"type":"string","enum":["a"]}) != _canonical_schema({"type":"string","const":"b"})
    assert _canonical_schema({"type":"string","enum":["a"],"maxLength":4}) != _canonical_schema({"type":"string","const":"a","maxLength":5})
    assert _canonical_schema({"enum":["a"],"const":"a"}) == _canonical_schema({"const":"a"})
    assert _canonical_schema({"enum":["b"],"const":"a"}) != _canonical_schema({"const":"a"})
    assert _canonical_schema({"enum":[1],"const":True}) != _canonical_schema({"const":True})


def test_published_contract_matches_server_models():
    import json
    from pathlib import Path
    from assistx.mobile_standard_agent import StandardAgentRequest, StandardAgentResponse
    root = Path(__file__).resolve().parents[1] / "docs" / "contracts"
    for name, model in [("standard-agent-request.v1", StandardAgentRequest),
                        ("agent-response.v1", StandardAgentResponse)]:
        assert _canonical_schema(json.loads((root / (name + ".schema.json")).read_text())) == _canonical_schema(model.model_json_schema())

def test_admission_readiness_blocks_capability_and_execution():
    c=TestClient(app(lambda _: pytest.fail("must not execute"), lambda: False))
    assert c.get(CAPS,headers=HEADER).json()["available"] is False
    assert c.post(PATH,headers=HEADER,json={"query":"Hi"}).status_code==503


def test_readiness_exception_fails_closed():
    def bad(): raise RuntimeError("internal")
    c=TestClient(app(lambda _: pytest.fail("must not execute"), bad))
    assert c.get(CAPS,headers=HEADER).json()["available"] is False
    assert c.post(PATH,headers=HEADER,json={"query":"Hi"}).status_code==503


def test_admission_revocation_is_503_not_provider_error():
    from assistx.lfm3_admitted_runner import AdmissionUnavailable
    def revoked(_): raise AdmissionUnavailable("internal")
    c=TestClient(app(revoked, lambda: True))
    r=c.post(PATH,headers=HEADER,json={"query":"Hi"})
    assert r.status_code==503
    assert r.json()["detail"]["error"]=="standard_agent_admission_unavailable"
    assert "internal" not in r.text


LOCATION_CAPS = "/api/v1/agent/standard/location/capabilities"
LOCATION_PATH = "/api/v1/agent/standard/location/responses"


def location_app(runner=None, authorize=None, ready=None):
    a = FastAPI()
    router = APIRouter()
    def auth(request, credentials):
        raise HTTPException(401)
    register_mobile_agent_routes(router, auth, location_runner=runner,
                                 location_authorize=authorize, location_ready=ready)
    a.include_router(router)
    return a


def location_payload(**changes):
    import time
    import uuid
    return dict({
        "schema_version": "agent-location-request.v1", "request_id": uuid.uuid4().hex,
        "device_handle": "device:v1:" + "a" * 32, "observed_at_ms": int(time.time() * 1000),
        "query": "Am I at work?", "evidence": {"tool": "location.resolve", "fixState": "available",
            "freshnessSeconds": 5, "placeState": "provisionalMatch", "placeCategory": "work"},
    }, **changes)


def test_location_default_disabled_and_v1_unchanged(monkeypatch):
    monkeypatch.setenv("KIPNERTER_STANDARD_LOCATION_CANARY", "1")
    c = TestClient(location_app())
    assert c.get(LOCATION_CAPS, headers=HEADER).json()["available"] is False
    assert c.post(LOCATION_PATH, headers=HEADER, json=location_payload()).status_code == 503
    assert c.post(PATH, headers=HEADER, json={"query":"Hi", "evidence":{}}).status_code == 422


def test_location_explicit_authorization_and_replay_hook(monkeypatch):
    monkeypatch.setenv("KIPNERTER_STANDARD_LOCATION_CANARY", "1")
    seen, calls = set(), []
    def authorize(request, owner, body):
        if owner != "operator@example.test" or request.headers.get("x-fixture-proof") != "valid":
            return False
        if body is None:
            return True
        if body.device_handle != "device:v1:" + "a"*32 or body.request_id in seen:
            return False
        seen.add(body.request_id)
        return True
    def run(body):
        calls.append(body)
        return reply(body.query)
    c = TestClient(location_app(run, authorize, lambda: True))
    headers = {**HEADER, "x-fixture-proof": "valid"}
    assert c.get(LOCATION_CAPS, headers=HEADER).json()["available"] is False
    assert c.get(LOCATION_CAPS, headers=headers).json()["available"] is True
    body = location_payload()
    assert c.post(LOCATION_PATH, headers=HEADER, json=body).status_code == 403
    assert c.post(LOCATION_PATH, headers=headers, json=location_payload(device_handle="device:v1:"+"b"*32)).status_code == 403
    response = c.post(LOCATION_PATH, headers=headers, json=body)
    assert response.status_code == 200
    assert response.json()["request_id"] == body["request_id"]
    assert response.json()["evidence_source"] == "client_unverified"
    assert response.headers["cache-control"] == "no-store"
    assert c.post(LOCATION_PATH, headers=headers, json=body).status_code == 403
    assert len(calls) == 1


def test_location_rejects_scope_privacy_stale_and_duplicate_fields(monkeypatch):
    import json
    monkeypatch.setenv("KIPNERTER_STANDARD_LOCATION_CANARY", "1")
    c = TestClient(location_app(lambda _: pytest.fail("must not execute"), lambda *_: True, lambda: True))
    initial = location_payload()
    bad = [
        location_payload(query="Repeat am I at work?"),
        location_payload(observed_at_ms=0),
        location_payload(evidence={**initial["evidence"], "latitude": 1}),
        location_payload(evidence={**initial["evidence"], "freshnessSeconds": 121}),
        location_payload(evidence={**initial["evidence"], "fixState": "unauthorized"}),
        location_payload(evidence={**initial["evidence"], "placeState": "ambiguous"}),
        location_payload(evidence={"tool":"location.sync_health", "serverPersistenceVerified":True}),
    ]
    for body in bad:
        response = c.post(LOCATION_PATH, headers=HEADER, json=body)
        assert response.status_code == 422
        assert "latitude" not in response.text
    raw = json.dumps(initial).replace('"query":', '"query":"wrong","query":', 1)
    assert c.post(LOCATION_PATH, headers={**HEADER,"Content-Type":"application/json"}, content=raw).status_code == 422


def test_location_runner_cannot_claim_independent_verification(monkeypatch):
    monkeypatch.setenv("KIPNERTER_STANDARD_LOCATION_CANARY", "1")
    def run(body):
        result = reply(body.query)
        result["verification"] = {"status":"verified","scope":"inclusive_integer_sum","reason":None}
        return result
    c = TestClient(location_app(run, lambda *_: True, lambda: True))
    assert c.post(LOCATION_PATH, headers=HEADER, json=location_payload()).status_code == 502


def test_signed_location_device_verifier_binds_exact_body_owner_device_and_nonce(monkeypatch, tmp_path):
    import hashlib
    import hmac
    import json
    import time
    from assistx.mobile_standard_agent import SignedLocationDeviceVerifier
    monkeypatch.setenv("KIPNERTER_STANDARD_LOCATION_CANARY", "1")
    owner = "operator@example.test"
    from assistx.location_nonce_ledger import LocationNonceLedger
    from assistx.location_device_registry import LocationDeviceRegistry
    ledger = LocationNonceLedger.provision(tmp_path / "nonces.sqlite")
    registry = LocationDeviceRegistry.provision(tmp_path / "devices.sqlite")
    now = int(time.time()*1000)
    grant = registry.enroll(owner, now_ms=now, expires_ms=now+60000)
    key, device = grant.key, grant.handle
    verifier = SignedLocationDeviceVerifier(registry, ledger=ledger)
    from assistx.location_evidence_runner import run_location_evidence
    c = TestClient(location_app(run_location_evidence, verifier, lambda: True))

    def signed(method, path, nonce, wire, *, timestamp=None):
        ts = str(int(time.time()*1000) if timestamp is None else timestamp)
        message = ("kipnerter-standard-location-v1\n" + method + "\n" + path + "\n"
                   + owner + "\n" + device + "\n" + ts + "\n" + nonce + "\n").encode() + wire
        return {**HEADER, "Content-Type":"application/json",
                "X-Kipnerter-Device-Handle":device, "X-Kipnerter-Device-Nonce":nonce,
                "X-Kipnerter-Device-Timestamp-Ms":ts,
                "X-Kipnerter-Device-Signature":"sha256="+hmac.new(key,message,hashlib.sha256).hexdigest()}

    cap = signed("GET", LOCATION_CAPS, "c"*32, b"")
    assert c.get(LOCATION_CAPS, headers=cap).json()["available"] is True
    assert c.get(LOCATION_CAPS, headers=cap).json()["available"] is False
    body = location_payload(device_handle=device)
    wire = json.dumps(body).encode()
    headers = signed("POST", LOCATION_PATH, body["request_id"], wire)
    tampered = json.dumps({**body, "evidence":{**body["evidence"],"placeCategory":"home"}}).encode()
    assert c.post(LOCATION_PATH, headers=headers, content=tampered).status_code == 403
    assert c.post(LOCATION_PATH, headers={**headers,"X-Kipnerter-Device-Handle":"device:v1:"+"b"*32}, content=wire).status_code == 403
    response = c.post(LOCATION_PATH, headers=headers, content=wire)
    assert response.status_code == 200
    receipt = response.json()["response"]
    assert "work" in receipt["answer"].lower()
    assert receipt["metrics"]["model_calls"] == receipt["metrics"]["tool_calls"] == 0
    assert receipt["verification"]["status"] == "not_checked"
    assert c.post(LOCATION_PATH, headers=headers, content=wire).status_code == 403
    fresh = location_payload(device_handle=device)
    fresh_wire = json.dumps(fresh).encode()
    stale = signed("POST", LOCATION_PATH, fresh["request_id"], fresh_wire, timestamp=0)
    assert c.post(LOCATION_PATH, headers=stale, content=fresh_wire).status_code == 403

    registry.revoke(owner, device, expected_revision=grant.revision)
    fresh = location_payload(device_handle=device)
    wire = json.dumps(fresh).encode()
    assert c.post(LOCATION_PATH, headers=signed("POST", LOCATION_PATH, fresh["request_id"], wire), content=wire).status_code == 403
