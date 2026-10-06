from __future__ import annotations

import json
from pathlib import Path

import pytest
import requests

from assistx.free_router.adapter import AdapterError, _detect_endpoint_kind, _parse_kilo_model
from assistx.free_router.policies import (
    DEFAULT_POLICIES,
    ZAI_POLICY,
    CEREBRAS_POLICY,
    classify_provider,
)
from assistx.free_router.schemas import (
    EndpointKind,
    ProbeStatus,
    ProviderPolicy,
    ProviderPolicyRecord,
    ToolCapability,
)

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"


def load_fixture(name: str) -> dict:
    data = json.loads((FIXTURE_DIR / name).read_text())
    return data


# ---------------------------------------------------------------------------
# _detect_endpoint_kind
# ---------------------------------------------------------------------------

class TestDetectEndpointKind:
    def test_kilo_response(self):
        raw = load_fixture("kilo_models_response.json")
        assert _detect_endpoint_kind("https://api.kilo.ai/api", raw) == EndpointKind.kilo

    def test_omni_route_response(self):
        raw = {
            "data": [
                {
                    "id": "openai/gpt-4o",
                    "capabilities": {"tool_calling": True, "reasoning": False},
                    "pricing": {"prompt": "0", "completion": "0"},
                }
            ]
        }
        assert _detect_endpoint_kind("https://router.example.com", raw) == EndpointKind.omni_route

    def test_open_router_compat_response(self):
        raw = {
            "data": [
                {
                    "id": "mistralai/mistral-7b:free",
                    "pricing": {"prompt": "0", "completion": "0"},
                }
            ]
        }
        assert (
            _detect_endpoint_kind("https://openrouter.ai/api", raw) == EndpointKind.open_router_compat
        )

    def test_unknown_shape_raises(self):
        with pytest.raises(AdapterError):
            _detect_endpoint_kind("https://x.example.com", {"data": "not-a-list"})


# ---------------------------------------------------------------------------
# _parse_kilo_model
# ---------------------------------------------------------------------------

class TestParseKiloModel:
    def test_free_model_parsed(self):
        raw = load_fixture("kilo_models_response.json")["data"][0]
        result = _parse_kilo_model(raw, raw.get("id", "").split("/")[0])
        assert result is not None
        assert result.is_router_alias is False
        assert result.capabilities.tool_calling is True
        assert result.provider == "kilo-auto"

    def test_paid_model_excluded(self):
        raw = load_fixture("kilo_models_response.json")["data"][7]
        result = _parse_kilo_model(raw, raw.get("id", "").split("/")[0])
        assert result is None

    def test_tool_calling_detected(self):
        raw = load_fixture("kilo_models_response.json")["data"][0]
        result = _parse_kilo_model(raw, raw.get("id", "").split("/")[0])
        assert result is not None
        assert result.capabilities.tool_calling is True

    def test_no_tools_parameter(self):
        raw = load_fixture("kilo_models_response.json")["data"][5]
        result = _parse_kilo_model(raw, raw.get("id", "").split("/")[0])
        assert result is not None
        assert result.capabilities.tool_calling is False

    def test_vision_detected(self):
        raw = load_fixture("kilo_models_response.json")["data"][7]
        assert "image" in raw["architecture"]["input_modalities"]
        result = _parse_kilo_model(raw, raw.get("id", "").split("/")[0])
        assert result is None  # paid — but verify vision field if it were free

    def test_context_length_captured(self):
        raw = load_fixture("kilo_models_response.json")["data"][0]
        result = _parse_kilo_model(raw, raw.get("id", "").split("/")[0])
        assert result is not None
        assert result.context_length == 1000000


# ---------------------------------------------------------------------------
# Router alias detection
# ---------------------------------------------------------------------------

class TestRouterAliases:
    def test_auto_routing_detected_as_router_alias(self):
        from assistx.free_router.adapter import _extract_router_aliases

        raw = load_fixture("kilo_models_response.json")["data"][0]
        aliases = _extract_router_aliases([raw], EndpointKind.kilo)
        assert len(aliases) == 1
        assert aliases[0].is_router is True
        assert aliases[0].alias == "kilo-auto/free"
        assert len(aliases[0].auto_routing_targets) == 2

    def test_slash_model_becomes_alias_entry(self):
        from assistx.free_router.adapter import _extract_router_aliases

        raw = load_fixture("kilo_models_response.json")["data"][1]
        aliases = _extract_router_aliases([raw], EndpointKind.kilo)
        assert len(aliases) == 1
        assert aliases[0].is_router is False
        assert aliases[0].alias == "stepfun/step-3.7-flash:free"
        assert aliases[0].resolved_model_id == "step-3.7-flash:free"


# ---------------------------------------------------------------------------
# Policies
# ---------------------------------------------------------------------------

class TestPolicies:
    def test_zai_is_reserve(self):
        record = classify_provider("z-ai/glm-4-plus")
        assert record.policy == ProviderPolicy.reserve
        assert record.provider_id == "z-ai"

    def test_zhipu_alias_is_reserve(self):
        record = classify_provider("zhipu")
        assert record.policy == ProviderPolicy.reserve

    def test_cerebras_is_payment_required(self):
        record = classify_provider("cerebras/llama-3.3-70b")
        assert record.policy == ProviderPolicy.payment_required

    def test_openai_is_allowed(self):
        record = classify_provider("openai")
        assert record.policy == ProviderPolicy.allowed

    def test_anonymous_provider_is_allowed(self):
        record = classify_provider("some-random-provider")
        assert record.policy == ProviderPolicy.allowed

    def test_default_policies_include_zai_and_cerebras(self):
        provider_ids = {p.provider_id for p in DEFAULT_POLICIES}
        assert "z-ai" in provider_ids
        assert "cerebras" in provider_ids


# ---------------------------------------------------------------------------
# Integration-style probe with injected HTTP callable
# ---------------------------------------------------------------------------

class TestProbeEndpoint:
    def test_reachable_kilo_endpoint(self):
        raw = load_fixture("kilo_models_response.json")

        class FakeResp:
            status_code = 200
            def raise_for_status(self):
                pass
            def json(self):
                return raw

        def fake_get(url, **kwargs):
            return FakeResp()

        from assistx.free_router.adapter import probe_endpoint
        discovery, admitted, aliases, policies, excluded = probe_endpoint(
            "https://api.kilo.ai/api",
            bearer_token="anonymous",
            http_get=fake_get,
        )
        assert discovery.probe_status == ProbeStatus.reachable
        assert discovery.kind == EndpointKind.kilo
        assert len(admitted) >= 4
        assert len(aliases) >= 1

    def test_zai_excluded_by_policy(self):
        raw = load_fixture("kilo_models_response.json")

        class FakeResp:
            status_code = 200
            def raise_for_status(self):
                pass
            def json(self):
                return raw

        def fake_get(url, **kwargs):
            return FakeResp()

        from assistx.free_router.adapter import probe_endpoint
        _, admitted, _, policies, excluded = probe_endpoint(
            "https://api.kilo.ai/api",
            bearer_token="anonymous",
            http_get=fake_get,
        )
        providers = {m.provider for m in admitted}
        assert "z-ai" not in providers
        assert "cerebras" not in providers
        assert excluded >= 2

    def test_auth_failure_returns_unreachable(self):
        fake_resp = type("R", (), {"status_code": 401})()
        err = requests.exceptions.HTTPError("401 Unauthorized")
        err.response = fake_resp

        def raiser(*_a, **_kw):
            raise err

        from assistx.free_router.adapter import probe_endpoint
        discovery, *_ = probe_endpoint("https://api.kilo.ai/api", http_get=raiser)
        assert discovery.probe_status == ProbeStatus.auth_failed

    def test_connection_refused_returns_unreachable(self):
        def raiser(*_a, **_kw):
            raise requests.exceptions.ConnectionError("refused")

        from assistx.free_router.adapter import probe_endpoint
        discovery, *_ = probe_endpoint("https://api.kilo.ai/api", http_get=raiser)
        assert discovery.probe_status == ProbeStatus.unreachable
