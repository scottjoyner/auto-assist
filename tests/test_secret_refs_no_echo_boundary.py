"""Fail-closed + no-echo boundary for metadata-only secret references.

Injected secret-shaped markers in ANY metadata field must be rejected, and the
rejection must never reproduce the injected value. Pure and in-memory: no
services, network, credentials, or real secrets are touched. Every sentinel
below is a fabricated non-secret string used only to drive the rejection path.
"""

import pytest

from assistx.secrets import SecretBinding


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


# Recognized marker prefix + a unique fabricated sentinel per field. None of
# these are real secrets; they exist only to prove the guard fires everywhere
# and stays silent about the rejected value.
_INJECTED = [
    ("secret_ref", "ghp_FAKE_SENTINEL_secretref_7b2e"),
    ("name", "sk-FAKE_SENTINEL_name_7b2e"),
    ("owner", "ghp_FAKE_SENTINEL_owner_7b2e"),
    ("consumer", "sk-FAKE_SENTINEL_consumer_7b2e"),
    ("scope", "Bearer FAKE_SENTINEL_scope_7b2e"),
    ("backend", "ghp_FAKE_SENTINEL_backend_7b2e"),
    ("provenance_ref", "sk-FAKE_SENTINEL_provenance_7b2e"),
    ("last_verified_at", "-----BEGIN FAKE_SENTINEL_verified_7b2e-----"),
]


@pytest.mark.parametrize("field_name, injected", _INJECTED)
def test_embedded_marker_is_rejected_without_echo(field_name, injected):
    with pytest.raises(ValueError) as exc_info:
        _binding(**{field_name: injected})

    message = str(exc_info.value)
    # Fail-closed: the guard rejects a recognizable marker in every field.
    assert "secret material" in message
    # No echo: the rejection names the field, never the fabricated value.
    assert "FAKE_SENTINEL" not in message
    assert injected not in message
