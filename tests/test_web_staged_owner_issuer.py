"""Disposable independent IdP and gateway keys; no live identity service."""
import hashlib
import json

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from assistx.mobile_gateway_owner import _verify
from assistx.mobile_unix_gateway_signer import _encode
from assistx.web_staged_owner_issuer import (
    WebOwnerDenied, WebStagedOwnerIssuer, request_nonce,
)

NOW = 1800000000
ISSUER = "https://fixture.example.ts.net"
AUDIENCE = "fixture-staged-api"
CLIENT = "fixture-browser-client"
LOGIN = "fixture@example.test"
PATH = "/api/v1/model/requests"
RID = "kmr:" + "a" * 32
BODY = json.dumps({"request_id": RID, "model_handle": "model:v1:" + "b" * 32,
                   "messages": [{"role": "user", "content": "fixture"}],
                   "temperature": 0.2, "max_tokens": 16, "stream": False}).encode()


@pytest.fixture(scope="module")
def keys():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048), Ed25519PrivateKey.generate()


@pytest.fixture
def harness(keys, monkeypatch):
    idp_key, gateway_key = keys
    monkeypatch.setenv("KIPNERTER_OWNER_ASSERTION_ISSUER", "fixture-gateway")
    monkeypatch.setenv("KIPNERTER_OWNER_ASSERTION_AUDIENCE", "fixture-assistx")
    config = dict(oidc_issuer=ISSUER, oidc_audience=AUDIENCE, oidc_client_id=CLIENT,
                  keys={"fixture-rsa": idp_key.public_key()},
                  roster=[{"sub": "user:123", "email": LOGIN, "owner_login": LOGIN}],
                  gateway_key=gateway_key, owner_issuer="fixture-gateway",
                  owner_audience="fixture-assistx", clock=lambda: NOW)
    issuer = WebStagedOwnerIssuer(**config)

    def token(method="POST", path=PATH, body=BODY, *, changes=None, header_changes=None,
              signer=idp_key, raw_claims=None):
        header = {"alg": "RS256", "typ": "JWT", "kid": "fixture-rsa"}
        header.update(header_changes or {})
        claims = {"iss": ISSUER, "aud": AUDIENCE, "azp": CLIENT, "sub": "user:123",
                  "email": LOGIN, "email_verified": True, "iat": NOW-2,
                  "auth_time": NOW-5, "exp": NOW+30, "nonce": request_nonce(method, path, body)}
        claims.update(changes or {})
        unsigned = _encode(json.dumps(header).encode()) + "." + _encode(
            raw_claims if raw_claims is not None else json.dumps(claims).encode())
        signature = signer.sign(unsigned.encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
        return unsigned + "." + _encode(signature)
    return issuer, token, config


@pytest.mark.parametrize("method,path,body", [("POST", PATH, BODY), ("GET", PATH+"/"+RID, b"")])
def test_independent_oidc_proof_matches_existing_assistx_receiver(harness, keys, method, path, body):
    issuer, token, _ = harness
    headers = issuer.issue_headers(idp_token=token(method, path, body), method=method, path=path, body=body)
    assert headers["Tailscale-User-Login"] == LOGIN
    assert "Authorization" not in headers
    assert _verify(headers["X-Kipnerter-Owner-Assertion"], key=keys[1].public_key(), login=LOGIN,
                   method=method, path=path, body=body, now=NOW) == {
        "owner_issuer": "fixture-gateway", "owner_subject": LOGIN, "authenticated": True}


@pytest.mark.parametrize("changes", [
    {"iss": "https://other.example.ts.net"}, {"aud": CLIENT}, {"azp": "other"},
    {"sub": "other"}, {"email": "other@example.test"}, {"email_verified": False},
    {"email_verified": None}, {"nonce": "wrong"}, {"iat": NOW+1}, {"exp": NOW},
    {"exp": NOW+300}, {"auth_time": NOW-61}, {"auth_time": NOW+1}, {"nbf": NOW+1},
    {"iat": True}, {"aud": [AUDIENCE]}, {"sub": ["user:123"]},
])
def test_signed_but_ineligible_identity_cannot_issue(harness, changes):
    issuer, token, _ = harness
    with pytest.raises(WebOwnerDenied, match="independent web owner evidence unavailable"):
        issuer.issue_headers(idp_token=token(changes=changes), method="POST", path=PATH, body=BODY)


def test_rejects_request_substitution_wrong_key_and_duplicate_claim(harness):
    issuer, token, _ = harness
    proof = token()
    for method, path, body in [("POST", PATH, BODY+b" "), ("GET", PATH+"/"+RID, b""),
                               ("POST", PATH+"?x=1", BODY), ("POST", PATH, b"{}")]:
        with pytest.raises(WebOwnerDenied):
            issuer.issue_headers(idp_token=proof, method=method, path=path, body=body)
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    for invalid in (token(signer=other), token(header_changes={"alg": "none"}),
                    token(header_changes={"jku": "https://invalid.example"}),
                    token(raw_claims=b'{"sub":"user:123","sub":"other"}')):
        with pytest.raises(WebOwnerDenied):
            issuer.issue_headers(idp_token=invalid, method="POST", path=PATH, body=BODY)


def test_configuration_rejects_generic_audience_or_duplicate_owner(harness):
    _, _, config = harness
    for changes in ({"oidc_audience": CLIENT}, {"roster": []},
                    {"roster": config["roster"] + [{"sub": "user:456", "email": "other@example.test",
                                                   "owner_login": LOGIN}]}):
        with pytest.raises(WebOwnerDenied):
            WebStagedOwnerIssuer(**{**config, **changes})
