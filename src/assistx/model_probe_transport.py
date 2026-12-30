"""Scope existing LM Studio authentication to the configured local endpoint."""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from urllib.parse import urlsplit


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.URLError("model catalog redirect refused")


def fetch_model_catalog(models_url: str, endpoint: dict) -> dict:
    auth_type = str(endpoint.get("auth_type") or "none").lower()
    headers = {}
    if auth_type == "bearer":
        base = os.getenv("OPENAI_BASE_URL", "").rstrip("/")
        expected = base + "/models" if base.endswith("/v1") else base + "/v1/models"
        parsed = urlsplit(models_url)
        token = os.getenv("OPENAI_API_KEY", "")
        # Never attach a shared credential to a graph-provided alternate URL.
        if (
            not base or models_url != expected or not token
            or parsed.scheme not in {"http", "https"}
            or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment
            or endpoint.get("node_id") != "x1-370"
        ):
            raise urllib.error.URLError("model catalog credential scope unavailable")
        headers["Authorization"] = "Bearer " + token
    elif auth_type != "none":
        raise urllib.error.URLError("unsupported model catalog authentication")
    request = urllib.request.Request(models_url, headers=headers, method="GET")
    # No ambient proxies or cross-origin redirects, including on bearer requests.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    with opener.open(request, timeout=10) as response:
        result = json.loads(response.read().decode())
    if not isinstance(result, dict):
        raise urllib.error.URLError("invalid model catalog response")
    return result
