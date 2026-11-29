from __future__ import annotations

import json
import math

from assistx.evaluation_registry import (
    DEFAULT_HARNESS_SUITES,
    _parse_env,
    _parse_harness_env,
    get_evaluation_suites,
    get_harness_suites,
    suite_for_family,
)


def test_builtin_registries_are_well_formed() -> None:
    suites = get_evaluation_suites()
    assert suites
    assert all(math.isfinite(suite.threshold) for suite in suites)
    assert all(0.0 <= suite.threshold <= 1.0 for suite in suites)
    assert all(suite.min_trials >= 1 for suite in DEFAULT_HARNESS_SUITES)
    assert get_harness_suites() == list(DEFAULT_HARNESS_SUITES)


def test_valid_evaluation_override_is_parsed(monkeypatch) -> None:
    monkeypatch.setenv(
        "ASSISTX_EVALUATION_SUITES",
        " nightly | analyst | yes | daily | 0.77 | Nightly check "
        ";disabled|other|off|weekly|0.5|Idle",
    )

    parsed = get_evaluation_suites()
    assert [suite.name for suite in parsed] == ["nightly", "disabled"]
    assert parsed[0].agent_class == "analyst"
    assert parsed[0].enabled is True
    assert parsed[0].threshold == 0.77
    assert parsed[0].description == "Nightly check"
    assert parsed[1].enabled is False


def test_non_finite_or_out_of_range_thresholds_are_rejected(monkeypatch) -> None:
    for bad in ("nan", "NaN", "inf", "-inf", "1e309", "5.0", "-0.1", "oops"):
        raw = f"bad|analyst|true|daily|{bad}|Unusable"
        monkeypatch.setenv("ASSISTX_EVALUATION_SUITES", raw)
        assert _parse_env(raw) == []
        # A wholly malformed override falls back to the built-in registry.
        assert get_evaluation_suites()[0].name == "financial_health_daily"


def test_valid_harness_override_is_parsed(monkeypatch) -> None:
    monkeypatch.setenv(
        "ASSISTX_HARNESS_SUITES",
        json.dumps(
            [
                {
                    "id": "custom.v1",
                    "schema_version": "suite.v2",
                    "task_families": "CODING",
                    "min_trials": 4,
                }
            ]
        ),
    )

    suites = get_harness_suites()
    assert len(suites) == 1
    assert suites[0].id == "custom.v1"
    assert suites[0].task_families == ("coding",)
    assert suites[0].min_trials == 4


def test_malformed_harness_override_falls_back_without_crashing(monkeypatch) -> None:
    for raw in (
        '[{"id":"x","min_trials":"abc"}]',
        '[{"id":"x","min_trials":{"bad":1}}]',
        '[{"id":"x","min_trials":[1]}]',
    ):
        monkeypatch.setenv("ASSISTX_HARNESS_SUITES", raw)
        assert _parse_harness_env(raw) == []
        assert get_harness_suites() == list(DEFAULT_HARNESS_SUITES)


def test_harness_override_skips_non_objects_and_blank_ids() -> None:
    raw = json.dumps(
        [
            None,
            "not-an-object",
            {"id": "   "},
            {"task_families": ["coding"]},
            {"id": "good.v1", "min_trials": 0},
        ]
    )

    suites = _parse_harness_env(raw)
    assert len(suites) == 1
    assert suites[0].id == "good.v1"
    assert suites[0].min_trials == 1


def test_suite_for_family_is_normalized_and_precedence_ordered(monkeypatch) -> None:
    monkeypatch.delenv("ASSISTX_HARNESS_SUITES", raising=False)
    assert suite_for_family("") is None
    assert suite_for_family(" UNKNOWN ") is None
    # Hermes qualification suites are registered first and win their families.
    assert suite_for_family(" Tool_Use ") == DEFAULT_HARNESS_SUITES[0]
    assert suite_for_family("long_context").id == "hermes_agent_context_pressure.v1"


def test_env_override_families_are_used_for_family_lookup(monkeypatch) -> None:
    monkeypatch.setenv(
        "ASSISTX_HARNESS_SUITES",
        json.dumps([{"id": "summary.v1", "task_families": [" Summarization "]}]),
    )
    assert suite_for_family("SUMMARIZATION").id == "summary.v1"
