import urllib.error
from unittest.mock import MagicMock
import pytest
from assistx.model_probe_transport import fetch_model_catalog, _NoRedirect

URL = "http://host.docker.internal:1234/v1/models"
EP = {"node_id": "x1-370", "auth_type": "bearer"}

@pytest.fixture
def transport(monkeypatch):
    monkeypatch.setenv("OPENAI_BASE_URL", URL.removesuffix("/models"))
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-token")
    opener = MagicMock()
    opener.open.return_value.__enter__.return_value.read.return_value = b'{"data":[]}'
    monkeypatch.setattr("urllib.request.build_opener", lambda *args: opener)
    return opener

def test_scoped_bearer(transport):
    assert fetch_model_catalog(URL, EP) == {"data": []}
    assert transport.open.call_args.args[0].get_header("Authorization") == "Bearer synthetic-token"

@pytest.mark.parametrize("url,endpoint", [(URL + "?x=1", EP), ("http://other:1234/v1/models", EP), (URL, {**EP, "node_id":"other"}), (URL, {**EP, "auth_type":"unknown"})])
def test_scope_failure_never_sends_request(transport, url, endpoint):
    with pytest.raises(urllib.error.URLError):
        fetch_model_catalog(url, endpoint)
    transport.open.assert_not_called()

def test_anonymous_does_not_inherit_bearer(transport):
    fetch_model_catalog("http://other:1234/v1/models", {"auth_type":"none"})
    assert transport.open.call_args.args[0].get_header("Authorization") is None

def test_missing_token_fails_closed(transport, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY")
    with pytest.raises(urllib.error.URLError):
        fetch_model_catalog(URL, EP)
    transport.open.assert_not_called()

def test_redirect_is_denied():
    with pytest.raises(urllib.error.URLError):
        _NoRedirect().redirect_request(None, None, 302, "", {}, "http://other")
