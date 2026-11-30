import pytest

from assistx.secrets import SecretBinding, SecretExposureState, SecretInventory


def test_binding_exposes_metadata_only():
    binding = SecretBinding(
        secret_ref="kv://fleet/x1-370/assistx/basic-auth",
        name="assistx-basic-auth",
        owner="assistx-api",
        consumer="x1-370/assistx-api",
        scope="assistx dashboard API",
        exposure_state=SecretExposureState.SUSPECTED,
    )
    metadata = binding.metadata()
    assert metadata["secret_ref"].startswith("kv://")
    assert "password" not in metadata
    assert "value" not in metadata


def test_secret_like_payload_is_rejected():
    with pytest.raises(ValueError, match="secret material"):
        SecretBinding(
            secret_ref="kv://fleet/x1-370/assistx/basic-auth",
            name="assistx-basic-auth",
            owner="assistx-api",
            consumer="x1-370/assistx-api",
            scope="Bearer actual-token-value",
        )


def test_inventory_deduplicates_same_consumer_reference():
    def make_binding():
        return SecretBinding(
            secret_ref="kv://fleet/x1-370/neo4j",
            name="neo4j-auth",
            owner="neo4j",
            consumer="x1-370",
            scope="bolt authentication",
        )

    inventory = SecretInventory()
    inventory.add(make_binding())
    inventory.add(make_binding())
    assert len(inventory.metadata()) == 1


def test_opaque_reference_fails_closed_without_echoing_injected_material():
    """A credential ref is opaque: embedded values and structured material are
    rejected, and the rejection never echoes the injected material.

    Synthetic values only; no real secret is read, printed or transmitted.
    """
    synthetic = "synthetic-not-a-real-secret"
    base = dict(
        name="assistx-basic-auth",
        owner="assistx-api",
        consumer="x1-370/assistx-api",
        scope="dashboard API",
    )
    # A reference must be a pointer, never a value-bearing string.
    for prefix in ("password=", "token=", "secret="):
        with pytest.raises(ValueError, match="must not embed a secret value") as info:
            SecretBinding(secret_ref=prefix + synthetic, **base)
        assert synthetic not in str(info.value)
    # Structured material in any field fails closed without echoing it.
    with pytest.raises(ValueError, match="opaque reference") as info:
        SecretBinding(
            secret_ref="kv://fleet/x1-370/assistx/basic-auth",
            provenance_ref={"token": synthetic},
            **base,
        )
    assert synthetic not in str(info.value)


def test_blank_reference_fails_closed():
    """A blank/whitespace-only reference is a boundary that must fail closed.

    Synthetic blanks only; no real secret is read, printed or transmitted.
    """
    base = dict(
        name="assistx-basic-auth",
        owner="assistx-api",
        consumer="x1-370/assistx-api",
        scope="dashboard API",
    )
    for blank in ("", "   ", "\t\n"):
        with pytest.raises(ValueError, match="non-empty opaque reference"):
            SecretBinding(secret_ref=blank, **base)
