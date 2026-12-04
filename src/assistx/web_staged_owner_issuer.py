"""Private staged-request issuer candidate, adapted from the P0 OIDC experiment.

No HTTP route, token acquisition, key provisioning or execution authority.
A real IdP must support a dedicated audience, signed request-bound nonce and
fresh auth_time. A portal session or generic OAuth bearer is insufficient.
Replay of the identical staged request is idempotent, not a new execution grant.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from .mobile_gateway_owner import _decode, _DOMAIN
from .mobile_unix_gateway_signer import _encode

_PATH = re.compile(r"/api/v1/model/requests(?:/kmr:[0-9a-f]{32})?\Z")
_LABEL = re.compile(r"[!-~]{1,160}\Z")
_LOGIN = re.compile(r"[a-z0-9][a-z0-9._+@-]{0,159}\Z")


class WebOwnerDenied(ValueError):
    pass


def _label(value, pattern=_LABEL):
    return type(value) is str and pattern.fullmatch(value) is not None


def _strict(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise WebOwnerDenied("duplicate JSON field")
        result[key] = value
    return result


def _json(raw):
    value = json.loads(raw, object_pairs_hook=_strict)
    if type(value) is not dict:
        raise WebOwnerDenied("invalid JSON object")
    return value


def _canon(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode()


def request_nonce(method, path, body):
    if (type(path) is not str or not _PATH.fullmatch(path)
            or (method, path == "/api/v1/model/requests") not in {("POST", True), ("GET", False)}
            or type(body) is not bytes or len(body) > 1024 * 1024
            or (method == "GET" and body) or (method == "POST" and not body)):
        raise WebOwnerDenied("invalid request binding")
    if method == "POST":
        doc = _json(body)
        if (set(doc) != {"request_id", "model_handle", "messages", "temperature", "max_tokens", "stream"}
                or not _label(doc["request_id"], re.compile(r"kmr:[0-9a-f]{32}\Z"))
                or doc["stream"] is not False):
            raise WebOwnerDenied("invalid staged request")
    return _encode(hashlib.sha256(b"kipnerter-web-owner-request-v1\0" +
                   _canon([method, path, hashlib.sha256(body).hexdigest()])).digest())


class WebStagedOwnerIssuer:
    """Use independently held pinned IdP keys and an explicit subject roster."""

    def __init__(self, *, oidc_issuer, oidc_audience, oidc_client_id, keys, roster,
                 gateway_key, owner_issuer, owner_audience, clock=None):
        try:
            parsed = urlsplit(oidc_issuer)
            if (parsed.scheme != "https" or not parsed.hostname or parsed.username
                    or parsed.password or parsed.path or parsed.query or parsed.fragment
                    or parsed.port not in (None, 443)
                    or not parsed.hostname.endswith(".ts.net")
                    or not all(_label(x) for x in (oidc_audience, oidc_client_id, owner_issuer, owner_audience))
                    or oidc_audience == oidc_client_id
                    or not isinstance(gateway_key, Ed25519PrivateKey)
                    or type(keys) is not dict or not 1 <= len(keys) <= 16
                    or type(roster) is not list or not 1 <= len(roster) <= 32):
                raise ValueError()
            self._keys = {}
            for kid, key in keys.items():
                if (not _label(kid) or not isinstance(key, rsa.RSAPublicKey)
                        or key.key_size < 2048 or key.key_size > 4096):
                    raise ValueError()
                self._keys[kid] = key
            self._roster = {}
            owners = set()
            for row in roster:
                if (type(row) is not dict or set(row) != {"sub", "email", "owner_login"}
                        or not _label(row["sub"]) or not _label(row["email"], _LOGIN)
                        or not _label(row["owner_login"], _LOGIN)
                        or row["sub"] in self._roster or row["owner_login"] in owners):
                    raise ValueError()
                owners.add(row["owner_login"])
                self._roster[row["sub"]] = (row["email"], row["owner_login"])
            self._issuer = oidc_issuer
            self._aud = oidc_audience
            self._client = oidc_client_id
            self._key = gateway_key
            self._owner_issuer = owner_issuer
            self._owner_aud = owner_audience
            self._clock = clock or (lambda: int(time.time()))
        except Exception:
            raise WebOwnerDenied("issuer configuration unavailable") from None

    def issue_headers(self, *, idp_token, method, path, body):
        try:
            nonce = request_nonce(method, path, body)
            if type(idp_token) is not str or not 1 <= len(idp_token) <= 8192:
                raise ValueError()
            head, data, sig = idp_token.split(".")
            header = _json(_decode(head))
            if (set(header) != {"alg", "typ", "kid"} or header["alg"] != "RS256"
                    or header["typ"] != "JWT" or not _label(header["kid"])):
                raise ValueError()
            self._keys[header["kid"]].verify(_decode(sig), (head + "." + data).encode("ascii"),
                                              padding.PKCS1v15(), hashes.SHA256())
            claims = _json(_decode(data))
            now = self._clock()
            if (type(now) is not int or now < 1 or claims.get("iss") != self._issuer
                    or claims.get("aud") != self._aud or claims.get("azp") != self._client
                    or claims.get("nonce") != nonce or not _label(claims.get("sub"))
                    or not _label(claims.get("email"), _LOGIN)
                    or claims.get("email_verified") is not True
                    or any(type(claims.get(k)) is not int for k in ("iat", "exp", "auth_time"))
                    or not now-60 <= claims["auth_time"] <= claims["iat"] <= now < claims["exp"]
                    or not 0 < claims["exp"]-claims["iat"] <= 120
                    or ("nbf" in claims and (type(claims["nbf"]) is not int or claims["nbf"] > now))):
                raise ValueError()
            email, login = self._roster[claims["sub"]]
            if claims["email"] != email:
                raise ValueError()
            assertion = _canon({"aud": self._owner_aud, "owner_issuer": self._owner_issuer,
                                "owner_subject": login, "method": method, "path": path,
                                "body_sha256": hashlib.sha256(body).hexdigest(),
                                "iat": now, "exp": min(now+20, claims["exp"], claims["auth_time"]+60)})
            # No assertion may outlive its source identity evidence.
            if json.loads(assertion)["exp"] <= now:
                raise ValueError()
            return {"Tailscale-User-Login": login,
                    "X-Kipnerter-Owner-Assertion": _encode(assertion)+"."+_encode(self._key.sign(_DOMAIN+assertion)),
                    "Content-Type": "application/json", "Cache-Control": "no-store"}
        except Exception:
            raise WebOwnerDenied("independent web owner evidence unavailable") from None
