"""Pure, hermetic fail-closed boundary checks for metadata-only secret references.

No services, credentials, network, or runtime state are touched: every case
exercises only in-memory validation of the opaque-reference models.
"""

import json

import pytest

from assistx.secrets import (
    SecretBinding,
    SecretExposureState,
    SecretInventory,
    SecretStatus,
)
from assistx.secrets.refs import _reject_secret_material


def _binding(**overrides):
    values = {
        "secret_ref": "kv://fleet/x1-370/assistx/basic-auth",
        "name": "assistx-basic-auth",
        "owner": "assistx-api",
        "consumer": "x1-370/assistx-api",
        "scope": "assistx dashboard API",
    }
    values.update(overrides)
    return SecretBinding(**values)


@pytest.mark.parametrize("structured", [{}, [], (), {"k": "v"}, ["x"], (1,)])
def test_structured_material_is_rejected_even_when_empty(structured):
    """Structured values are never an opaque reference, regardless of content."""
    with pytest.raises(ValueError, match="structured secret material"):
        _reject_secret_material(structured, "provenance_ref")


@pytest.mark.parametrize(
    "field_name",
    [
        "password", "passwd", "secret_value", "token_value", "api_key",
        "apikey", "API-KEY", "private_key", "private-key", "credential_value",
        "Bearer",
    ],
)
def test_sensitive_field_name_with_value_is_rejected(field_name):
    with pytest.raises(ValueError, match="must not contain secret material"):
        _reject_secret_material("placeholder", field_name)


def test_empty_sensitive_field_value_is_not_rejected():
    """The guard rejects material, not the empty placeholder itself."""
    _reject_secret_material("", "password")
    _reject_secret_material(None, "password")


@pytest.mark.parametrize(
    "marker",
    [
        "-----BEGIN OPENSSH PRIVATE KEY-----",
        "Bearer actual-token-value",
        "ghp_1234567890abcdef",
        "sk-1234567890abcdef",
    ],
)
def test_secret_markers_are_rejected_in_any_field(marker):
    with pytest.raises(ValueError, match="resembles secret material"):
        _binding(scope=f"routing note: {marker}")


@pytest.mark.parametrize("prefix", ["password=", "token=", "secret=", "Bearer "])
def test_secret_ref_must_not_embed_a_value(prefix):
    with pytest.raises(ValueError, match="secret"):
        _binding(secret_ref=f"{prefix}hunter2")


@pytest.mark.parametrize("blank", ["", "   ", "\t\n"])
def test_blank_secret_ref_is_rejected(blank):
    with pytest.raises(ValueError, match="non-empty opaque reference"):
        _binding(secret_ref=blank)


def test_valid_binding_metadata_is_opaque_and_json_serializable():
    binding = _binding(
        status=SecretStatus.ACTIVE,
        exposure_state=SecretExposureState.REMEDIATED,
        provenance_ref="receipt://2026-11-30/proof",
        last_verified_at="2026-11-30T00:00:00Z",
    )
    metadata = binding.metadata()
    assert metadata == {
        "secret_ref": "kv://fleet/x1-370/assistx/basic-auth",
        "name": "assistx-basic-auth",
        "owner": "assistx-api",
        "consumer": "x1-370/assistx-api",
        "scope": "assistx dashboard API",
        "backend": "unselected",
        "status": "active",
        "exposure_state": "remediated",
        "provenance_ref": "receipt://2026-11-30/proof",
        "last_verified_at": "2026-11-30T00:00:00Z",
    }
    # Transport-safe representation must survive a stdlib JSON round trip.
    assert json.loads(json.dumps(metadata)) == metadata
    assert not {"value", "password", "token", "credential"} & metadata.keys()


def test_inventory_dedupe_key_is_ref_plus_consumer():
    inventory = SecretInventory()
    inventory.add(_binding(secret_ref="kv://a/x", consumer="node-a"))
    inventory.add(_binding(secret_ref="kv://a/x", consumer="node-a"))
    inventory.add(_binding(secret_ref="kv://a/x", consumer="node-b"))
    inventory.add(_binding(secret_ref="kv://b/x", consumer="node-a"))
    assert [(m["secret_ref"], m["consumer"]) for m in inventory.metadata()] == [
        ("kv://a/x", "node-a"),
        ("kv://a/x", "node-b"),
        ("kv://b/x", "node-a"),
    ]
