"""Fixed Strata relay boundary for an externally owned claim-bound transport.

No listener, credential provisioning, grant creation, or default authorization.
The deployment owner must supply an atomic one-use claim/slot authorization
callback and authenticated request ingress. A successful catalog is not admission.
"""
from dataclasses import dataclass
import hashlib
import hmac
import json
from types import MappingProxyType
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


MAX_REQUEST = 1024 * 1024
MAX_RESPONSE = 256 * 1024
TARGETS = MappingProxyType({
    "local/qwen4-35b-a3b-strata-compact": (
        "http://127.0.0.1:18084", "qwen4-35b-a3b-compact"),
    "local/xwing-qwen4-35b-a3b-strata-compact": (
        "http://127.0.0.1:19183", "strata/qwen4-35b-a3b-compact"),
})


class RelayDenied(ValueError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise RelayDenied("duplicate JSON field")
        result[key] = value
    return result


def decode(raw):
    return json.loads(raw, object_pairs_hook=unique_object,
                      parse_constant=lambda _: (_ for _ in ()).throw(
                          RelayDenied("nonfinite JSON")))


def fixed_fetch(root, method, path, wire, timeout):
    url = root + path
    request = Request(url, data=wire if method == "POST" else None,
                      method=method, headers={"Accept": "application/json",
                                               "Content-Type": "application/json"})
    with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=timeout) as response:
        if response.status != 200 or response.geturl() != url:
            raise RelayDenied("upstream origin or status mismatch")
        raw = response.read(MAX_RESPONSE + 1)
    if not 1 <= len(raw) <= MAX_RESPONSE:
        raise RelayDenied("upstream size invalid")
    return raw


@dataclass(frozen=True)
class StrataRelay:
    alias: str
    credential: object
    consume_claim: object = None
    fetch: object = fixed_fetch

    def __post_init__(self):
        if self.alias not in TARGETS or not callable(self.credential) or not callable(self.fetch):
            raise RelayDenied("invalid fixed relay binding")

    def handle(self, *, authorization, method, path, body=b"", timeout=5):
        """Invoke only behind restricted authenticated ingress.

        consume_claim(alias, sha256_of_wire, max_tokens) must independently
        and atomically consume an unexpired one-use claim/physical slot grant.
        Missing, uncertain, or false authorization must never forward.
        """
        secret = self.credential(self.alias)
        if (type(secret) is not str or not 32 <= len(secret) <= 2048
                or any(not 33 <= ord(c) <= 126 for c in secret)
                or type(authorization) is not str
                or len(authorization) > 2055
                or not hmac.compare_digest(authorization.encode("utf-8"),
                                           ("Bearer " + secret).encode("ascii"))):
            raise RelayDenied("authentication required")
        if type(timeout) not in (int, float) or not 0.1 <= timeout <= 900:
            raise RelayDenied("invalid timeout")
        root, model = TARGETS[self.alias]
        if (method, path) == ("GET", "/v1/models") and body == b"":
            raw = self.fetch(root, method, path, None, timeout)
            if type(raw) is not bytes or not 1 <= len(raw) <= MAX_RESPONSE:
                raise RelayDenied("catalog size invalid")
            doc = decode(raw)
            rows = doc.get("data") if isinstance(doc, dict) else None
            if not isinstance(rows, list) or not any(
                    isinstance(x, dict) and x.get("id") == model for x in rows):
                raise RelayDenied("catalog identity mismatch")
            return json.dumps({"object": "list", "data": [
                {"id": model, "object": "model"}]}).encode()
        if (method, path) != ("POST", "/v1/chat/completions"):
            raise RelayDenied("route denied")
        if not callable(self.consume_claim):
            raise RelayDenied("independent claim authorization required")
        if type(body) is not bytes or not 1 <= len(body) <= MAX_REQUEST:
            raise RelayDenied("request size invalid")
        doc = decode(body)
        if (not isinstance(doc, dict) or doc.get("model") != model
                or doc.get("stream") is not False
                or type(doc.get("max_tokens")) is not int
                or not 1 <= doc["max_tokens"] <= 1024
                or not isinstance(doc.get("messages"), list) or not doc["messages"]):
            raise RelayDenied("request binding mismatch")
        # No retries or fallback after consuming the authorization.
        if self.consume_claim(self.alias, hashlib.sha256(body).hexdigest(),
                              doc["max_tokens"]) is not True:
            raise RelayDenied("claim authorization denied")
        raw = self.fetch(root, method, path, body, timeout)
        if type(raw) is not bytes or not 1 <= len(raw) <= MAX_RESPONSE:
            raise RelayDenied("response size invalid")
        response = decode(raw)
        if not isinstance(response, dict) or response.get("model") != model:
            raise RelayDenied("response identity mismatch")
        return raw
