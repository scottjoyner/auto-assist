#!/usr/bin/env python3
"""Focused tests for read-only provider credential/capacity inventory."""
from __future__ import annotations

import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "scripts"))

import free_subagent_supervisor as supervisor


def _models() -> list[dict]:
    return [
        {
            "id": "kilo/nvidia/nemotron-3-super-120b-a12b:free",
            "provider": "kilo",
            "pricing": {"prompt": "0", "completion": "0"},
        },
        {
            "id": "openrouter/free",
            "provider": "openrouter",
            "pricing": {"prompt": "0", "completion": "0"},
        },
        {
            "id": "cerebras/gpt-oss-120b",
            "provider": "cerebras",
            "pricing": {"prompt": "0", "completion": "0"},
        },
        {
            "id": "groq/llama-free",
            "provider": "groq",
            "pricing": {"prompt": "0", "completion": "0"},
        },
        {
            "id": "xai/grok-free",
            "provider": "xai",
            "pricing": {"prompt": "0", "completion": "0"},
        },
        {
            "id": "zai/glm-4.7-flash",
            "provider": "zai",
            "pricing": {"prompt": "0", "completion": "0"},
        },
    ]


def test_provider_state_requires_observed_qualification_for_external_free_tiers():
    model = {
        "id": "groq/llama-free",
        "provider": "groq",
        "pricing": {"prompt": "0", "completion": "0"},
    }
    assert supervisor.provider_state(model) == "unqualified"
    assert (
        supervisor.provider_state(
            model, {"credential_present": True, "usable": True}
        )
        == "usable"
    )
    assert (
        supervisor.provider_state(
            model,
            {
                "credential_present": True,
                "usable": True,
                "rate_limited": True,
            },
        )
        == "rate_limited"
    )


def test_observed_payment_required_wins_for_cerebras():
    model = {
        "id": "cerebras/gpt-oss-120b",
        "provider": "cerebras",
        "pricing": {"prompt": "0", "completion": "0"},
    }
    assert (
        supervisor.provider_state(
            model,
            {
                "credential_present": True,
                "usable": True,
                "payment_required": True,
            },
        )
        == "payment_required"
    )


def test_credential_inventory_detects_sources_without_returning_secrets(tmp_path):
    openai_secret = "or-secret-never-emit"
    groq_secret = "groq-secret-never-emit"
    cohere_secret = "cohere-secret-never-emit"

    opencode = tmp_path / "opencode-auth.json"
    opencode.write_text(
        json.dumps(
            {
                "openrouter": {"type": "api", "key": openai_secret},
                "providers": {"groq": {"api_key": groq_secret}},
            }
        )
    )
    hermes_auth = tmp_path / "hermes-auth.json"
    hermes_auth.write_text(json.dumps({"providers": {}}))
    hermes_env = tmp_path / "hermes.env"
    hermes_env.write_text(f"COHERE_API_KEY={cohere_secret}\n")

    records = supervisor.provider_credential_inventory(
        environ={},
        opencode_auth_path=opencode,
        hermes_auth_path=hermes_auth,
        hermes_env_path=hermes_env,
        router_credential_providers={"xai"},
        local_lmstudio_models=["toolcall-v5-3b-combined-r2"],
    )
    by_provider = {row["provider"]: row for row in records}

    assert by_provider["openrouter"]["credential_sources"] == ["opencode_auth"]
    assert by_provider["groq"]["credential_sources"] == ["opencode_auth"]
    assert by_provider["cohere"]["credential_sources"] == ["hermes_env"]
    assert by_provider["xai"]["credential_sources"] == ["router"]
    assert by_provider["kilo"]["credential_present"] is False
    assert by_provider["kilo"]["route_sources"] == ["anonymous"]
    assert by_provider["kilo"]["usable_without_credential"] is True
    assert by_provider["lmstudio"]["route_sources"] == ["local_runtime"]
    assert by_provider["lmstudio"]["local_model_count"] == 1
    assert by_provider["zai"]["reserve_only"] is True

    serialized = json.dumps(records, sort_keys=True)
    for secret in (openai_secret, groq_secret, cohere_secret):
        assert secret not in serialized


def test_env_credentials_are_presence_only(tmp_path):
    records = supervisor.provider_credential_inventory(
        environ={
            "CEREBRAS_API_KEY": "cerebras-secret",
            "GROK_API_KEY": "xai-secret",
        },
        opencode_auth_path=tmp_path / "missing1",
        hermes_auth_path=tmp_path / "missing2",
        hermes_env_path=tmp_path / "missing3",
    )
    by_provider = {row["provider"]: row for row in records}
    assert by_provider["cerebras"]["credential_present"] is True
    assert by_provider["cerebras"]["credential_sources"] == ["environment"]
    assert by_provider["xai"]["credential_present"] is True
    assert "cerebras-secret" not in json.dumps(records)
    assert "xai-secret" not in json.dumps(records)


def test_build_inventory_combines_catalog_credentials_and_observed_evidence():
    credentials = [
        {
            "provider": "kilo",
            "credential_present": False,
            "credential_sources": [],
            "route_sources": ["anonymous"],
            "usable_without_credential": True,
            "local_model_count": 0,
            "reserve_only": False,
        },
        {
            "provider": "cerebras",
            "credential_present": True,
            "credential_sources": ["opencode_auth"],
            "route_sources": [],
            "usable_without_credential": False,
            "local_model_count": 0,
            "reserve_only": False,
        },
        {
            "provider": "groq",
            "credential_present": False,
            "credential_sources": [],
            "route_sources": [],
            "usable_without_credential": False,
            "local_model_count": 0,
            "reserve_only": False,
        },
        {
            "provider": "xai",
            "credential_present": True,
            "credential_sources": ["router"],
            "route_sources": [],
            "usable_without_credential": False,
            "local_model_count": 0,
            "reserve_only": False,
        },
        {
            "provider": "zai",
            "credential_present": True,
            "credential_sources": ["opencode_auth"],
            "route_sources": [],
            "usable_without_credential": False,
            "local_model_count": 0,
            "reserve_only": True,
        },
    ]
    inventory = supervisor.build_provider_inventory(
        _models(),
        credentials,
        observed_by_provider={
            "cerebras": {"payment_required": True},
            "xai": {"usable": True},
            "groq": {"usable": True},
        },
    )
    by_provider = {row["provider"]: row for row in inventory}

    assert by_provider["kilo"]["state"] == "usable"
    assert by_provider["cerebras"]["state"] == "payment_required"
    assert by_provider["groq"]["state"] == "unqualified"
    assert by_provider["xai"]["state"] == "usable"
    assert by_provider["zai"]["reserve_only"] is True
    assert by_provider["openrouter"]["alias_model_count"] == 1
    assert by_provider["cerebras"]["exact_model_count"] == 1
    assert by_provider["cerebras"]["observed_evidence"] == ["payment_required"]


def test_inventory_does_not_promote_catalog_zero_cost_without_credential():
    inventory = supervisor.build_provider_inventory(
        [
            {
                "id": "xai/grok-free",
                "provider": "xai",
                "pricing": {"prompt": "0", "completion": "0"},
            }
        ],
        [],
        observed_by_provider={"xai": {"usable": True}},
    )
    xai = next(row for row in inventory if row["provider"] == "xai")
    assert xai["credential_present"] is False
    assert xai["state"] == "unqualified"


def test_route_kind_handles_prefixed_router_aliases():
    assert supervisor.route_kind("openrouter/free") == "alias"
    assert supervisor.route_kind("groq/auto") == "alias"
    assert supervisor.route_kind("xai/router") == "alias"
    assert supervisor.route_kind("cerebras/gpt-oss-120b") == "exact"


def test_zai_remains_reserve_only():
    assert supervisor.pool_tier("zai") == "zai-reserve"
    assert "zai-reserve" in supervisor.RESERVE_ONLY_POOLS


def test_provider_inventory_cli_emits_safe_projection(monkeypatch, capsys):
    monkeypatch.setattr(
        supervisor,
        "provider_credential_inventory",
        lambda **kwargs: [
            {
                "provider": "kilo",
                "credential_present": False,
                "credential_sources": [],
                "route_sources": ["anonymous"],
                "usable_without_credential": True,
                "local_model_count": 0,
                "reserve_only": False,
            }
        ],
    )
    monkeypatch.setattr(
        supervisor,
        "enumerate_free_models",
        lambda fixture_path=None: [
            {
                "id": "kilo/exact-free-model",
                "provider": "kilo",
                "pricing": {"prompt": "0", "completion": "0"},
            }
        ],
    )

    assert supervisor.main(["--provider-inventory"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["read_only"] is True
    assert payload["secrets_exposed"] is False
    assert payload["provider_inventory"][0]["provider"] == "kilo"
    assert payload["provider_inventory"][0]["state"] == "usable"
