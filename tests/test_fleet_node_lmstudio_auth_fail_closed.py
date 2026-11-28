"""Hermetic fail-closed checks for opt-in LM Studio bearer handling.

Every HTTP interaction is intercepted with a fake and every credential is a
synthetic tmp_path value: no live provider, server, port, or real token.
"""
from __future__ import annotations

import base64
import io
from pathlib import Path
import urllib.error
import urllib.request

import pytest
from assistx import fleet_node_agent
from assistx.lm_studio_client_auth import LMStudioAuthHold, headers_for_request

MODEL_URL = "http://127.0.0.1:1234/v1/models"
CHAT_URL = "http://localhost:1234/v1/chat/completions"
TOKEN = "synthetic-fail-closed-token-20261128"


def _token_file(tmp_path: Path, contents: str | bytes = TOKEN, mode: int = 0o600) -> Path:
    path = tmp_path / "lm-token"
    path.write_bytes(contents.encode() if isinstance(contents, str) else contents)
    path.chmod(mode)
    return path


def _required(monkeypatch: pytest.MonkeyPatch, token_file: Path | None) -> None:
    monkeypatch.setenv("FLEET_LM_AUTH_POLICY", "required")
    if token_file is None:
        monkeypatch.delenv("FLEET_LM_TOKEN_FILE", raising=False)
    else:
        monkeypatch.setenv("FLEET_LM_TOKEN_FILE", str(token_file))


class NoNetwork:
    """urlopen stand-in that fails the test if any request is attempted."""

    def __init__(self) -> None:
        self.calls: list[object] = []

    def __call__(self, request: object, timeout: int | None = None) -> object:
        self.calls.append(request)
        pytest.fail("no HTTP request may follow a failed auth precondition")


class Response:
    status = 200

    def __enter__(self) -> Response:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False

    def read(self) -> bytes:
        return b'{"data":[]}'


@pytest.mark.parametrize(
    ("contents", "reason"),
    [
        (b"", "lmstudio_token_size_invalid"),
        (b"\n", "lmstudio_token_size_invalid"),
        (b" " * 20, "lmstudio_token_format_invalid"),
        (b"\t" * 20, "lmstudio_token_format_invalid"),
        (b"short", "lmstudio_token_size_invalid"),
        (TOKEN.encode() + b"\r\n", "lmstudio_token_format_invalid"),
        (TOKEN.encode() + b" \n", "lmstudio_token_format_invalid"),
        (TOKEN.encode() + b"\n\n", "lmstudio_token_format_invalid"),
    ],
)
def test_empty_whitespace_or_malformed_token_denied_before_network(
    monkeypatch, tmp_path, contents, reason
):
    token_file = _token_file(tmp_path, contents)
    _required(monkeypatch, token_file)
    spy = NoNetwork()
    monkeypatch.setattr(urllib.request, "urlopen", spy)

    with pytest.raises(LMStudioAuthHold, match=reason) as caught:
        fleet_node_agent._http("GET", MODEL_URL)

    assert spy.calls == []
    error = str(caught.value)
    assert TOKEN not in error
    assert str(token_file) not in error


def test_non_ascii_token_denied_before_network(monkeypatch, tmp_path):
    token_file = _token_file(tmp_path, TOKEN.encode() + b"\xc3\xa9" + b"x" * 12)
    _required(monkeypatch, token_file)
    spy = NoNetwork()
    monkeypatch.setattr(urllib.request, "urlopen", spy)

    with pytest.raises(LMStudioAuthHold, match="lmstudio_token_encoding_invalid"):
        fleet_node_agent._http("GET", MODEL_URL)

    assert spy.calls == []


@pytest.mark.parametrize("policy", ["", "REQUIRED", "required ", "legacy "])
def test_nonrequired_or_malformed_policy_denies_valid_token(monkeypatch, tmp_path, policy):
    token_file = _token_file(tmp_path)
    monkeypatch.setenv("FLEET_LM_AUTH_POLICY", policy)
    monkeypatch.setenv("FLEET_LM_TOKEN_FILE", str(token_file))
    spy = NoNetwork()
    monkeypatch.setattr(urllib.request, "urlopen", spy)

    with pytest.raises(LMStudioAuthHold, match="lmstudio_auth_policy_invalid"):
        fleet_node_agent._http("GET", MODEL_URL)

    assert spy.calls == []


@pytest.mark.parametrize("header_name", ["Authorization", "authorization", "AuThOrIzAtIoN"])
def test_configured_authorization_header_takes_precedence_over_env_token(
    monkeypatch, tmp_path, header_name
):
    token_file = _token_file(tmp_path)
    _required(monkeypatch, token_file)
    injected = "Bearer injected-not-the-file-token"
    supplied = {header_name: injected, "X-Trace": "synthetic"}
    spy = NoNetwork()
    monkeypatch.setattr(urllib.request, "urlopen", spy)

    with pytest.raises(LMStudioAuthHold, match="lmstudio_conflicting_auth") as caught:
        fleet_node_agent._http("GET", MODEL_URL, headers=supplied)

    assert spy.calls == []
    assert supplied == {header_name: injected, "X-Trace": "synthetic"}
    error = str(caught.value)
    assert injected not in error and TOKEN not in error


def test_basic_auth_tuple_takes_precedence_over_env_token(monkeypatch, tmp_path):
    token_file = _token_file(tmp_path)
    _required(monkeypatch, token_file)
    secret = "synthetic-basic-secret-20261128"
    encoded = base64.b64encode(f"agent:{secret}".encode()).decode()
    spy = NoNetwork()
    monkeypatch.setattr(urllib.request, "urlopen", spy)

    with pytest.raises(LMStudioAuthHold, match="lmstudio_conflicting_auth") as caught:
        fleet_node_agent._http("GET", MODEL_URL, auth=("agent", secret))

    assert spy.calls == []
    error = str(caught.value)
    assert secret not in error and encoded not in error and TOKEN not in error


def test_conflict_denied_before_missing_token_file(monkeypatch):
    _required(monkeypatch, None)
    spy = NoNetwork()
    monkeypatch.setattr(urllib.request, "urlopen", spy)

    with pytest.raises(LMStudioAuthHold, match="lmstudio_conflicting_auth"):
        fleet_node_agent._http("GET", MODEL_URL, headers={"Authorization": "Bearer injected"})

    assert spy.calls == []


def test_explicit_environment_overrides_process_policy(monkeypatch, tmp_path):
    _required(monkeypatch, _token_file(tmp_path))

    assert headers_for_request(MODEL_URL, None, None, environment={}) == {}


def test_headers_are_copied_and_token_not_written_into_caller_dict(tmp_path):
    token_file = _token_file(tmp_path)
    env = {"FLEET_LM_AUTH_POLICY": "required", "FLEET_LM_TOKEN_FILE": str(token_file)}
    supplied = {"X-Trace": "synthetic"}

    result = headers_for_request(MODEL_URL, None, supplied, environment=env)

    assert result == {"X-Trace": "synthetic", "Authorization": "Bearer " + TOKEN}
    assert supplied == {"X-Trace": "synthetic"}


def test_token_appears_only_in_one_authorization_header(monkeypatch, tmp_path):
    _required(monkeypatch, _token_file(tmp_path))
    seen: list[urllib.request.Request] = []

    def fake_urlopen(request, timeout):
        seen.append(request)
        return Response()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    status, _ = fleet_node_agent._http(
        "POST", CHAT_URL, data={"model": "synthetic"}, headers={"X-Trace": "synthetic"}
    )

    assert status == 200
    assert len(seen) == 1
    headers = seen[0].headers
    assert [value for key, value in headers.items() if key.casefold() == "authorization"] == [
        "Bearer " + TOKEN
    ]
    assert all(TOKEN not in str(value) for key, value in headers.items() if key.casefold() != "authorization")


def test_non_json_http_error_echoing_bearer_is_not_returned(monkeypatch, tmp_path):
    _required(monkeypatch, _token_file(tmp_path))
    exc = urllib.error.HTTPError(
        MODEL_URL,
        401,
        "Unauthorized",
        {},
        io.BytesIO(b"echoed credential: " + TOKEN.encode()),
    )
    monkeypatch.setattr(urllib.request, "urlopen", lambda *args, **kwargs: (_ for _ in ()).throw(exc))

    status, body = fleet_node_agent._http("GET", MODEL_URL)

    assert status == 401
    assert TOKEN not in str(body)
    assert exc.fp is None or exc.fp.closed
