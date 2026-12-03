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


def app(runner=None, ready=None, exact=None):
    a = FastAPI()
    router = APIRouter()
    def auth(request, credentials):
        raise HTTPException(401)
    register_mobile_agent_routes(router, auth, standard_runner=runner, standard_ready=ready, standard_exact_tools=exact)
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
    """Normalize only equivalent singleton Literal enum/const encodings."""
    if isinstance(value, list):
        return [_canonical_schema(item) for item in value]
    if not isinstance(value, dict):
        return value
    normalized = {key: _canonical_schema(item) for key, item in value.items()}
    values = normalized.get("enum")
    if isinstance(values, list) and len(values) == 1:
        if "const" not in normalized:
            normalized["const"] = values[0]
            normalized.pop("enum")
        elif normalized["const"] == values[0]:
            # Pydantic minor versions may emit both equivalent keywords.
            normalized.pop("enum")
    return normalized


def test_singleton_literal_normalization_does_not_hide_contract_drift():
    assert _canonical_schema({"type":"string","enum":["a"]}) == _canonical_schema({"type":"string","const":"a"})
    assert _canonical_schema({"type":"string","enum":["a","b"]}) != _canonical_schema({"type":"string","const":"a"})
    assert _canonical_schema({"type":"string","enum":["a"]}) != _canonical_schema({"type":"string","const":"b"})
    assert _canonical_schema({"type":"string","enum":["a"],"maxLength":4}) != _canonical_schema({"type":"string","const":"a","maxLength":5})


def test_singleton_literal_normalization_handles_redundant_const_and_enum():
    assert _canonical_schema({"type":"string","const":"a","enum":["a"]}) == {"type":"string","const":"a"}
    assert _canonical_schema({"type":"string","const":"a","enum":["b"]}) != {"type":"string","const":"a"}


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

def test_opt_in_exact_arithmetic_works_when_models_unavailable():
    from assistx.lfm3_exact_tools import ExactTools
    c=TestClient(app(lambda _:pytest.fail("inference"),lambda:False,ExactTools()))
    caps=c.get(CAPS,headers=HEADER).json()
    assert caps["available"] is False and caps["exact_arithmetic_available"] is True
    r=c.post(PATH,headers=HEADER,json={"query":"Sum integers 1 to 100."})
    assert r.status_code==200 and "5,050" in r.json()["answer"]
    assert r.json()["metrics"]["model_calls"]==0
    assert c.post(PATH,headers=HEADER,json={"query":"Hello"}).status_code==503
    assert c.post(PATH,headers=HEADER,json={"query":"Delegate this calculation to the other worker: sum integers 1 to 100."}).status_code==503

def test_exact_only_registration_respects_canary_and_identity(monkeypatch):
    from assistx.lfm3_exact_tools import ExactTools
    c=TestClient(app(exact=ExactTools()))
    body={"query":"Sum integers 1 to 100."}
    assert c.post(PATH,headers=HEADER,json=body).status_code==200
    assert c.post(PATH,json=body).status_code==401
    assert c.post(PATH,headers={"Tailscale-User-Login":"other@example.test"},json=body).status_code==403
    monkeypatch.delenv("KIPNERTER_STANDARD_AGENT_CANARY")
    assert c.post(PATH,headers=HEADER,json=body).status_code==503
    assert c.get(CAPS,headers=HEADER).json()["exact_arithmetic_available"] is False

def test_exact_arithmetic_not_blocked_by_active_model_turn():
    from assistx.lfm3_exact_tools import ExactTools
    entered,release=threading.Event(),threading.Event()
    def slow(q):
        entered.set()
        assert release.wait(5)
        return reply(q)
    c=TestClient(app(slow,exact=ExactTools()))
    with ThreadPoolExecutor(max_workers=1) as pool:
        f=pool.submit(c.post,PATH,headers=HEADER,json={"query":"Hello"})
        try:
            assert entered.wait(5)
            r=c.post(PATH,headers=HEADER,json={"query":"Sum integers 1 to 100."})
            assert r.status_code==200 and r.json()["metrics"]["model_calls"]==0
        finally:release.set()
        assert f.result(timeout=5).status_code==200
