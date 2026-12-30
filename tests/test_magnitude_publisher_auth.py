import pytest
from fastapi import HTTPException
from starlette.requests import Request

from assistx.magnitude_publisher_auth import magnitude_publisher_identity


def request(values=()):
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/fleet/magnitude-execution-observations/x",
            "headers": [(b"x-magnitude-publisher-token", value) for value in values],
            "query_string": b"",
            "server": ("test", 80),
            "client": ("test", 1),
            "scheme": "http",
        }
    )


def test_dedicated_token_is_required_and_scoped(monkeypatch):
    monkeypatch.delenv("MAGNITUDE_ASSISTX_PUBLISHER_TOKEN", raising=False)
    with pytest.raises(HTTPException) as exc:
        magnitude_publisher_identity(request([b"synthetic-publisher-token-0123456789abcdef"]))
    assert exc.value.status_code == 503
    monkeypatch.setenv("MAGNITUDE_ASSISTX_PUBLISHER_TOKEN", "synthetic-publisher-token-0123456789abcdef")
    assert (
        magnitude_publisher_identity(request([b"synthetic-publisher-token-0123456789abcdef"]))
        == "magnitude-observation-publisher"
    )


def test_short_server_secret_is_rejected_as_misconfiguration(monkeypatch):
    monkeypatch.setenv("MAGNITUDE_ASSISTX_PUBLISHER_TOKEN", "short")
    with pytest.raises(HTTPException) as exc:
        magnitude_publisher_identity(request([b"short"]))
    assert exc.value.status_code == 503


def test_wrong_missing_duplicate_and_non_ascii_tokens_fail_closed(monkeypatch):
    monkeypatch.setenv("MAGNITUDE_ASSISTX_PUBLISHER_TOKEN", "synthetic-publisher-token-0123456789abcdef")
    for headers in (
        (),
        (b"wrong",),
        (b"synthetic-publisher-token-0123456789abcdef", b"synthetic-publisher-token-0123456789abcdef"),
        (b"\xff",),
    ):
        with pytest.raises(HTTPException) as exc:
            magnitude_publisher_identity(request(headers))
        assert exc.value.status_code == 401


def test_operator_or_router_token_is_not_a_publisher_token(monkeypatch):
    monkeypatch.setenv("MAGNITUDE_ASSISTX_PUBLISHER_TOKEN", "dedicated-publisher-token-0123456789abcdef")
    monkeypatch.setenv("ASSISTX_INTERNAL_SERVICE_TOKEN", "router-token")
    with pytest.raises(HTTPException) as exc:
        magnitude_publisher_identity(request([b"router-token"]))
    assert exc.value.status_code == 401
