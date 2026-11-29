"""Hermetic coverage for passive-control mode normalization.

No Neo4j, network, or environment is involved: these tests exercise the pure
state-derivation helpers and the pre-write validation branch only.
"""

from __future__ import annotations

import pytest

from assistx.passive_control import (
    VALID_MODES,
    PassiveControlIn,
    _normalize_mode,
    build_control_state,
    default_passive_control_state,
    recommended_agent_status_for_mode,
    set_passive_control_state,
)


def _no_neo() -> None:
    raise AssertionError("invalid mode must be rejected before any store access")


@pytest.mark.parametrize(
    "mode",
    ["", "   ", "\t\n", None, 0, False, [], {}, "garbage", "ENABLED-ish", "enabled;paused"],
)
def test_build_control_state_fails_closed_on_blank_or_unrecognized_mode(mode: object) -> None:
    state = build_control_state(mode)

    assert state["mode"] == "paused"
    assert state["mode"] in VALID_MODES
    assert state["passive_allowed"] is False
    assert state["new_claims_allowed"] is False
    assert state["renewals_allowed"] is False
    assert state["recommended_agent_status"] == "paused"
    assert state["ok"] is True


@pytest.mark.parametrize("mode", sorted(VALID_MODES))
def test_build_control_state_preserves_valid_modes(mode: str) -> None:
    state = build_control_state(f"  {mode.upper()}  ")

    assert state["mode"] == mode
    assert state["passive_allowed"] is (mode == "enabled")
    assert state["new_claims_allowed"] is (mode == "enabled")
    assert state["renewals_allowed"] is (mode in {"enabled", "draining"})
    assert state["recommended_agent_status"] == recommended_agent_status_for_mode(mode)


def test_default_state_is_explicitly_enabled() -> None:
    state = default_passive_control_state()

    assert state["mode"] == "enabled"
    assert state["passive_allowed"] is True
    assert state["new_claims_allowed"] is True


@pytest.mark.parametrize("mode", ["", "   ", "garbage", "enabled;paused", None])
def test_set_passive_control_state_rejects_invalid_mode_before_store_access(mode: object) -> None:
    result = set_passive_control_state(_no_neo, PassiveControlIn(mode=str(mode)))

    assert result["ok"] is False
    assert result["reason"] == "invalid_mode"
    assert "mode must be one of" in result["message"]


def test_normalize_mode_is_lexical_only() -> None:
    assert _normalize_mode("  DRaining \n") == "draining"
    assert _normalize_mode(None) == ""
    assert _normalize_mode(0) == "0"
    assert _normalize_mode(False) == "false"
    assert _normalize_mode([]) == "[]"
