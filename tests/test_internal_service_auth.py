from __future__ import annotations

from starlette.requests import Request

from assistx.internal_service_auth import internal_service_identity


def _request(token: str | None) -> Request:
    headers = []
    if token is not None:
        headers.append((b"x-assistx-internal-token", token.encode()))
    return Request({
        "type": "http",
        "method": "GET",
        "path": "/api/router/runtime-projection",
        "headers": headers,
        "query_string": b"",
        "server": ("test", 80),
        "client": ("test", 1),
        "scheme": "http",
    })


def test_internal_service_token_requires_both_configured_and_supplied(monkeypatch):
    monkeypatch.delenv("ASSISTX_INTERNAL_SERVICE_TOKEN", raising=False)
    assert internal_service_identity(_request("synthetic-token")) is None

    monkeypatch.setenv("ASSISTX_INTERNAL_SERVICE_TOKEN", "synthetic-token")
    assert internal_service_identity(_request(None)) is None
    assert internal_service_identity(_request("wrong-token")) is None


def test_internal_service_token_matches_constant_scope(monkeypatch):
    monkeypatch.setenv("ASSISTX_INTERNAL_SERVICE_TOKEN", " synthetic-token ")
    assert internal_service_identity(_request("synthetic-token")) == "assistx-internal-service"


def test_duplicate_internal_service_headers_fail_closed(monkeypatch):
    monkeypatch.setenv("ASSISTX_INTERNAL_SERVICE_TOKEN", "synthetic-token")
    for values in (
        (b"synthetic-token", b"wrong-token"),
        (b"wrong-token", b"synthetic-token"),
        (b"synthetic-token", b"synthetic-token"),
    ):
        request = _request(None)
        request.scope["headers"] = [(b"x-assistx-internal-token", value) for value in values]
        assert internal_service_identity(request) is None


def test_non_ascii_internal_service_header_fails_closed(monkeypatch):
    monkeypatch.setenv("ASSISTX_INTERNAL_SERVICE_TOKEN", "synthetic-token")
    request = _request(None)
    request.scope["headers"] = [(b"x-assistx-internal-token", b"\xff")]
    assert internal_service_identity(request) is None
