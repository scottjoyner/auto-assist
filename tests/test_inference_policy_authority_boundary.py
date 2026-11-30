"""Bounded, in-memory tests for the policy authority-boundary validator.

``validate_policy`` is a pure helper: it normalizes one policy record and
fails closed if the record requests any dispatch/approval/claim/mutation/
routing authority, a model load, or an execution mode other than observe-only.
No matrix file, endpoint, environment variable or database is involved.
"""

from __future__ import annotations

import pytest

from assistx.inference_policy_experiment import (
    AUTHORITY_FIELDS,
    DEFAULT_AUTHORITY,
    canonical_sha256,
    validate_policy,
)


def policy(**changes):
    """Minimal in-memory policy record; no real node or endpoint is named."""
    value = {
        "policy_id": "synthetic-policy",
        "node_id": "synthetic-node",
        "model_handle": "synthetic-model",
        "backend": "synthetic-backend",
        "quantization": "q4",
        "speculation": "none",
        "context_tokens": 32768,
        "concurrency": 1,
        "endpoint_env": "SYNTHETIC_URL",
    }
    value.update(changes)
    return value


def test_valid_policy_is_normalized_with_a_deterministic_bound_hash():
    first = validate_policy(policy())
    second = validate_policy(policy())

    assert first == second
    assert first["allow_model_load"] is False
    assert first["execution_mode"] == "observe_only"
    assert first["authority"] == DEFAULT_AUTHORITY
    assert first["accepted_response_models"] == ["synthetic-model"]
    assert first["api_key_env"] is None
    assert first["telemetry_env"] is None
    unsigned = {key: value for key, value in first.items() if key != "policy_sha256"}
    assert first["policy_sha256"] == canonical_sha256(unsigned)


def test_normalized_authority_is_isolated_from_the_input_mapping():
    supplied = dict(DEFAULT_AUTHORITY)
    normalized = validate_policy(policy(authority=supplied))

    assert normalized["authority"] == supplied
    assert normalized["authority"] is not supplied
    assert normalized["authority"] is not DEFAULT_AUTHORITY


@pytest.mark.parametrize(
    "field",
    (
        "policy_id",
        "node_id",
        "model_handle",
        "backend",
        "quantization",
        "speculation",
        "context_tokens",
        "concurrency",
        "endpoint_env",
    ),
)
def test_missing_required_field_is_rejected(field):
    value = policy()
    del value[field]

    with pytest.raises(ValueError, match="missing required fields"):
        validate_policy(value)


def test_non_object_policy_is_rejected():
    with pytest.raises(ValueError, match="policy must be an object"):
        validate_policy(["synthetic-policy"])


@pytest.mark.parametrize("field", AUTHORITY_FIELDS)
def test_every_authority_field_fails_closed_when_widened(field):
    authority = dict(DEFAULT_AUTHORITY)
    authority[field] = True

    with pytest.raises(ValueError, match=f"authority.{field} must be false"):
        validate_policy(policy(authority=authority))


@pytest.mark.parametrize("sentinel", [None, 0, "false", []])
def test_authority_fields_require_the_false_singleton(sentinel):
    authority = dict(DEFAULT_AUTHORITY)
    authority["mutation_allowed"] = sentinel

    with pytest.raises(ValueError, match="authority.mutation_allowed must be false"):
        validate_policy(policy(authority=authority))


def test_non_object_authority_is_rejected():
    with pytest.raises(ValueError, match="authority must be an object"):
        validate_policy(policy(authority=["false"]))


@pytest.mark.parametrize("value", [True, None, 0, "false"])
def test_model_load_must_be_the_false_singleton(value):
    with pytest.raises(ValueError, match="allow_model_load must be false"):
        validate_policy(policy(allow_model_load=value))


@pytest.mark.parametrize("value", ["act", "OBSERVE_ONLY", "dispatch"])
def test_execution_mode_must_be_observe_only(value):
    with pytest.raises(ValueError, match="execution_mode must be observe_only"):
        validate_policy(policy(execution_mode=value))


@pytest.mark.parametrize("value", ["bad-name", "has space", "api.URL"])
def test_endpoint_env_must_be_an_environment_variable_name(value):
    with pytest.raises(ValueError, match="endpoint_env must be an environment"):
        validate_policy(policy(endpoint_env=value))


def test_telemetry_env_is_required_only_when_requested():
    with pytest.raises(ValueError, match="telemetry_env is required"):
        validate_policy(policy(telemetry_required=True))

    normalized = validate_policy(policy(telemetry_required=True, telemetry_env="SYN_TEL"))
    assert normalized["telemetry_required"] is True
    assert normalized["telemetry_env"] == "SYN_TEL"


@pytest.mark.parametrize(
    "field",
    (
        "telemetry_env",
        "telemetry_token_env",
        "expected_runtime_revision_env",
        "expected_launch_config_sha256_env",
    ),
)
def test_optional_env_fields_reject_non_names(field):
    with pytest.raises(ValueError, match=f"{field} must be an environment"):
        validate_policy(policy(**{field: "bad-name"}))


@pytest.mark.parametrize("value", [[], ["  "], "synthetic-model"])
def test_accepted_response_models_must_be_a_nonempty_list(value):
    with pytest.raises(ValueError, match="accepted_response_models"):
        validate_policy(policy(accepted_response_models=value))


def test_accepted_response_models_are_string_normalized():
    normalized = validate_policy(policy(accepted_response_models=["synthetic-model", 7]))
    assert normalized["accepted_response_models"] == ["synthetic-model", "7"]


@pytest.mark.parametrize("field", ["context_tokens", "concurrency"])
@pytest.mark.parametrize("value", [0, -1])
def test_positive_integer_fields_fail_closed(field, value):
    with pytest.raises(ValueError, match=f"{field} must be positive"):
        validate_policy(policy(**{field: value}))
