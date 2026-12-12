import hashlib
import json
import pytest
from assistx.strata_relay_boundary import StrataRelay, RelayDenied, TARGETS

AUTH = "Bearer " + "a" * 48
R9, XW = tuple(TARGETS)


def wire(alias=R9, **kwargs):
    d = {"model": TARGETS[alias][1], "stream": False, "max_tokens": 64,
         "messages": [{"role": "user", "content": "Review"}]}
    d.update(kwargs)
    return json.dumps(d).encode()


def fixture(alias=R9, claim=None):
    calls = []

    def fetch(root, method, path, body, timeout):
        calls.append((root, method, path, body))
        model = TARGETS[alias][1]
        if method == "GET":
            return json.dumps({"data": [{"id": model}, {"id": "unrelated"}]}).encode()
        return json.dumps({"model": model, "choices": []}).encode()

    return StrataRelay(alias, lambda _: "a" * 48, claim, fetch), calls


@pytest.mark.parametrize("alias", [R9, XW])
def test_catalog_exact_host_and_sanitized(alias):
    relay, calls = fixture(alias)
    d = json.loads(relay.handle(authorization=AUTH, method="GET", path="/v1/models"))
    assert d["data"] == [{"id": TARGETS[alias][1], "object": "model"}]
    assert calls == [(TARGETS[alias][0], "GET", "/v1/models", None)]


@pytest.mark.parametrize("authorization", [None, "", "Bearer " + "b"*48,
    "Bearer " + "a"*48 + "\n", "Bearer " + "é"*48])
def test_authentication_denied_before_upstream(authorization):
    relay, calls = fixture()
    with pytest.raises(RelayDenied):
        relay.handle(authorization=authorization, method="GET", path="/v1/models")
    assert not calls


@pytest.mark.parametrize("method,path", [("GET", "/metrics"), ("GET", "/v1/models?x=1"),
    ("POST", "/v1/models"), ("GET", "/v1/chat/completions"), ("PUT", "/v1/chat/completions")])
def test_route_allowlist(method, path):
    relay, calls = fixture(claim=lambda *a: True)
    with pytest.raises(RelayDenied):
        relay.handle(authorization=AUTH, method=method, path=path)
    assert not calls


def test_no_claim_owner_never_forwards():
    relay, calls = fixture()
    with pytest.raises(RelayDenied, match="independent claim"):
        relay.handle(authorization=AUTH, method="POST", path="/v1/chat/completions", body=wire())
    assert not calls


@pytest.mark.parametrize("body", [wire(XW), wire(stream=True), wire(max_tokens=True),
    wire(max_tokens=1025), wire(messages=[]), b'{"model":"x","model":"y"}'])
def test_invalid_request_never_consumes_claim(body):
    relay, calls = fixture(claim=lambda *a: pytest.fail("claim consumed"))
    with pytest.raises(RelayDenied):
        relay.handle(authorization=AUTH, method="POST", path="/v1/chat/completions", body=body)
    assert not calls


@pytest.mark.parametrize("alias", [R9, XW])
def test_single_use_claim_and_exact_wire(alias):
    consumed = []

    def claim(a, digest, limit):
        if consumed:
            return False
        consumed.append((a, digest, limit))
        return True

    relay, calls = fixture(alias, claim)
    body = wire(alias)
    assert json.loads(relay.handle(authorization=AUTH, method="POST",
                      path="/v1/chat/completions", body=body))["model"] == TARGETS[alias][1]
    assert consumed == [(alias, hashlib.sha256(body).hexdigest(), 64)]
    assert calls == [(TARGETS[alias][0], "POST", "/v1/chat/completions", body)]
    with pytest.raises(RelayDenied, match="claim authorization denied"):
        relay.handle(authorization=AUTH, method="POST", path="/v1/chat/completions", body=body)
    assert len(calls) == 1


def test_no_retry_on_uncertain_upstream_effect():
    calls = []

    def fail(*args):
        calls.append(args)
        raise TimeoutError()

    relay = StrataRelay(R9, lambda _: "a"*48, lambda *a: True, fail)
    with pytest.raises(TimeoutError):
        relay.handle(authorization=AUTH, method="POST", path="/v1/chat/completions", body=wire())
    assert len(calls) == 1


def test_wrong_catalog_and_response_denied():
    relay = StrataRelay(R9, lambda _: "a"*48, lambda *a: True,
                       lambda *a: b'{"data":[{"id":"other"}],"model":"other"}')
    with pytest.raises(RelayDenied, match="catalog identity"):
        relay.handle(authorization=AUTH, method="GET", path="/v1/models")
    with pytest.raises(RelayDenied, match="response identity"):
        relay.handle(authorization=AUTH, method="POST", path="/v1/chat/completions", body=wire())


def test_fixed_upstreams_pin_persistent_transport():
    assert TARGETS["local/qwen4-35b-a3b-strata-compact"] == (
        "http://127.0.0.1:18084", "qwen4-35b-a3b-compact")
    assert TARGETS["local/xwing-qwen4-35b-a3b-strata-compact"] == (
        "http://127.0.0.1:19184", "strata/qwen4-35b-a3b-compact")
    relay, calls = fixture(XW)
    relay.handle(authorization=AUTH, method="GET", path="/v1/models")
    assert calls == [("http://127.0.0.1:19184", "GET", "/v1/models", None)]
