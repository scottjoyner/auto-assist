from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"


def load_fixture(name: str) -> dict:
    return json.loads((FIXTURE_DIR / name).read_text())


class TestEmitProjection:
    def test_projection_schema_version(self, monkeypatch):
        raw = load_fixture("kilo_models_response.json")
        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.raise_for_status = MagicMock()
        fake_resp.json.return_value = raw
        monkeypatch.setattr(
            "assistx.free_router.adapter.requests.get", lambda *a, **kw: fake_resp
        )

        from assistx.free_router.projection import emit_projection
        projection = emit_projection("https://api.kilo.ai/api")
        assert projection.schema_version == "free-router-projection/v1"

    def test_projection_has_timestamp(self, monkeypatch):
        raw = load_fixture("kilo_models_response.json")
        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.raise_for_status = MagicMock()
        fake_resp.json.return_value = raw
        monkeypatch.setattr(
            "assistx.free_router.adapter.requests.get", lambda *a, **kw: fake_resp
        )

        from assistx.free_router.projection import emit_projection
        projection = emit_projection("https://api.kilo.ai/api")
        assert projection.probe_timestamp_utc.endswith("Z") or "+00:00" in projection.probe_timestamp_utc

    def test_projection_qualifies_free_models(self, monkeypatch):
        raw = load_fixture("kilo_models_response.json")
        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.raise_for_status = MagicMock()
        fake_resp.json.return_value = raw
        monkeypatch.setattr(
            "assistx.free_router.adapter.requests.get", lambda *a, **kw: fake_resp
        )

        from assistx.free_router.projection import emit_projection
        projection = emit_projection("https://api.kilo.ai/api")
        assert len(projection.qualified_free_models) >= 4

    def test_projection_excludes_paid_models(self, monkeypatch):
        raw = load_fixture("kilo_models_response.json")
        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.raise_for_status = MagicMock()
        fake_resp.json.return_value = raw
        monkeypatch.setattr(
            "assistx.free_router.adapter.requests.get", lambda *a, **kw: fake_resp
        )

        from assistx.free_router.projection import emit_projection
        projection = emit_projection("https://api.kilo.ai/api")
        model_ids = [m.model_id for m in projection.qualified_free_models]
        assert "anthropic/claude-sonnet-5" not in model_ids

    def test_projection_has_router_aliases(self, monkeypatch):
        raw = load_fixture("kilo_models_response.json")
        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.raise_for_status = MagicMock()
        fake_resp.json.return_value = raw
        monkeypatch.setattr(
            "assistx.free_router.adapter.requests.get", lambda *a, **kw: fake_resp
        )

        from assistx.free_router.projection import emit_projection
        projection = emit_projection("https://api.kilo.ai/api")
        assert len(projection.router_aliases) >= 1

    def test_projection_zai_reserve_policy_present(self, monkeypatch):
        raw = load_fixture("kilo_models_response.json")
        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.raise_for_status = MagicMock()
        fake_resp.json.return_value = raw
        monkeypatch.setattr(
            "assistx.free_router.adapter.requests.get", lambda *a, **kw: fake_resp
        )

        from assistx.free_router.projection import emit_projection
        projection = emit_projection("https://api.kilo.ai/api")
        policy_ids = {p.provider_id for p in projection.provider_policies}
        assert "z-ai" in policy_ids
        zai = next(p for p in projection.provider_policies if p.provider_id == "z-ai")
        assert zai.policy.value == "reserve"

    def test_projection_cerebras_payment_required_policy_present(self, monkeypatch):
        raw = load_fixture("kilo_models_response.json")
        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.raise_for_status = MagicMock()
        fake_resp.json.return_value = raw
        monkeypatch.setattr(
            "assistx.free_router.adapter.requests.get", lambda *a, **kw: fake_resp
        )

        from assistx.free_router.projection import emit_projection
        projection = emit_projection("https://api.kilo.ai/api")
        policy_ids = {p.provider_id for p in projection.provider_policies}
        assert "cerebras" in policy_ids
        cb = next(p for p in projection.provider_policies if p.provider_id == "cerebras")
        assert cb.policy.value == "payment_required"

    def test_projection_excluded_models_list(self, monkeypatch):
        raw = load_fixture("kilo_models_response.json")
        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.raise_for_status = MagicMock()
        fake_resp.json.return_value = raw
        monkeypatch.setattr(
            "assistx.free_router.adapter.requests.get", lambda *a, **kw: fake_resp
        )

        from assistx.free_router.projection import emit_projection
        projection = emit_projection("https://api.kilo.ai/api")
        excluded_providers = {e["provider"] for e in projection.excluded_models}
        assert "z-ai" in excluded_providers
        assert "cerebras" in excluded_providers

    def test_projection_json_serialisable(self, monkeypatch):
        raw = load_fixture("kilo_models_response.json")
        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.raise_for_status = MagicMock()
        fake_resp.json.return_value = raw
        monkeypatch.setattr(
            "assistx.free_router.adapter.requests.get", lambda *a, **kw: fake_resp
        )

        from assistx.free_router.projection import emit_projection
        projection = emit_projection("https://api.kilo.ai/api")
        dumped = projection.model_dump_json()
        parsed = json.loads(dumped)
        assert "schema_version" in parsed
        assert "qualified_free_models" in parsed
        assert "provider_policies" in parsed

    def test_projection_unreachable_endpoint(self):
        def raiser(*_a, **_kw):
            raise requests.exceptions.ConnectionError("connection refused")

        from assistx.free_router.projection import emit_projection
        projection = emit_projection(
            "https://api.kilo.ai/api",
            http_get=raiser,
        )
        assert projection.endpoint.probe_status.value == "unreachable"
        assert len(projection.qualified_free_models) == 0
