"""Health must observe dependency visibility without triggering model loading."""
from unittest.mock import Mock
import pytest
from assistx import runtime

@pytest.mark.parametrize('status,payload,expected', [(200,{'data':[{'id':'local-model'}]},'ok'),(200,{'data':[]},'degraded'),(401,{},'degraded'),(200,{'data':'invalid'},'degraded')])
def test_health_only_observes_one_listing(monkeypatch,status,payload,expected):
    monkeypatch.setenv('LLM_BACKEND','openai')
    monkeypatch.setenv('OPENAI_BASE_URL','http://example.invalid/v1')
    monkeypatch.setenv('LLM_HEALTH_TIMEOUT_S','1.5')
    monkeypatch.setenv('LLM_MODEL','local-model')
    response=Mock(ok=status==200,status_code=status)
    response.json.return_value=payload
    get=Mock(return_value=response)
    monkeypatch.setattr(runtime.requests,'get',get)
    result=runtime._check_llm()
    get.assert_called_once_with('http://example.invalid/v1/models',timeout=1.5)
    assert result['status']==expected
    assert result['inference_admitted'] is False
    assert result['completion_verified'] is False

@pytest.mark.parametrize('budget',['0','2.1','nan','invalid'])
def test_invalid_budget_never_contacts_endpoint(monkeypatch,budget):
    monkeypatch.setenv('LLM_HEALTH_TIMEOUT_S',budget)
    get=Mock(side_effect=AssertionError('network should not be contacted'))
    monkeypatch.setattr(runtime.requests,'get',get)
    result=runtime._check_llm()
    get.assert_not_called()
    assert result['status']=='down'
    assert result['completion_verified'] is False

def test_timeout_does_not_retry_or_claim_inference(monkeypatch):
    monkeypatch.setenv('LLM_HEALTH_TIMEOUT_S','1.5')
    monkeypatch.setenv('LLM_BACKEND','openai')
    get=Mock(side_effect=runtime.requests.exceptions.Timeout('bounded probe'))
    monkeypatch.setattr(runtime.requests,'get',get)
    result=runtime._check_llm()
    assert get.call_count==1
    assert result['status']=='down'
    assert result['inference_admitted'] is False
    assert result['completion_verified'] is False


def test_default_health_probe_budget_is_one_second(monkeypatch):
    monkeypatch.delenv('LLM_HEALTH_TIMEOUT_S', raising=False)
    monkeypatch.setenv('LLM_BACKEND', 'openai')
    response = Mock(ok=True, status_code=200)
    response.json.return_value = {'data': [{'id': 'local-model'}]}
    get = Mock(return_value=response)
    monkeypatch.setattr(runtime.requests, 'get', get)
    runtime._check_llm()
    get.assert_called_once_with('http://host.docker.internal:1234/v1/models', timeout=1.0)
@pytest.mark.parametrize("configured,ids,status,visible", [
    ("expected", ["expected"], "ok", True),
    ("expected", ["other"], "degraded", False),
    ("expected", ["EXPECTED", "expected-v2"], "degraded", False),
    ("expected", [" expected "], "degraded", False),
    ("123", [123], "degraded", False),
    ("expected", [], "degraded", False),
    ("", ["other"], "ok", None),
])
def test_configured_model_visibility_is_exact(monkeypatch, configured, ids, status, visible):
    monkeypatch.setenv("LLM_BACKEND", "openai")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://example.invalid/v1")
    monkeypatch.setenv("LLM_MODEL", configured)
    response = Mock(ok=True, status_code=200)
    response.json.return_value = {"data": [{"id": v} for v in ids]}
    get = Mock(return_value=response)
    monkeypatch.setattr(runtime.requests, "get", get)
    result = runtime._check_llm()
    assert result["status"] == status
    assert result["configured_model_visible"] is visible
    assert result["inference_admitted"] is False
    assert result["completion_verified"] is False
    assert get.call_count == 1
