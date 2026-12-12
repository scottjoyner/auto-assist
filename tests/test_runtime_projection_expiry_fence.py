"""Pure expiry-fence contract for the runtime-projection gating helper.

No Neo4j, Redis, network, clock or environment state is used: the helper only
casts a scalar and compares it against an explicit ``now_ms``. These cases pin
the fail-closed boundary shared by its five gating call sites.
"""

from __future__ import annotations

import pytest

from assistx.runtime_projection import RuntimeProjectionBlocked, _required_expiry


@pytest.mark.parametrize("value", [1_000_001, "1000001"])
def test_future_expiry_is_returned_as_int(value) -> None:
    assert _required_expiry(value, "canonical", 1_000_000) == 1_000_001


@pytest.mark.parametrize("value", [1_000_000, 999_999, 0, -1])
def test_expiry_at_or_before_now_fails_closed(value) -> None:
    with pytest.raises(RuntimeProjectionBlocked, match="canonical evidence is expired"):
        _required_expiry(value, "canonical", 1_000_000)


@pytest.mark.parametrize("value", [None, "", "not-a-timestamp", object()])
def test_missing_or_unparseable_expiry_fails_closed(value) -> None:
    with pytest.raises(RuntimeProjectionBlocked, match="model expiry is missing or invalid"):
        _required_expiry(value, "model", 1_000_000)


def test_label_identifies_which_gate_rejected_the_evidence() -> None:
    with pytest.raises(RuntimeProjectionBlocked, match="^capacity evidence is expired$"):
        _required_expiry(1, "capacity", 2)
