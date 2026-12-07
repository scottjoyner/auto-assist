"""Compact benchmark identity must never substitute for Balanced."""
import pytest
from assistx.core_endpoint_harnesses import (
    CORE_HARNESSES, match_core_harness, plan_core_endpoint,
    resolve_projected_endpoint,
)
from assistx.core_executor_dispatch import DEFAULT_FAMILY
from test_core_endpoint_harnesses import projected

COMPACT = "local/qwen4-35b-a3b-strata-compact"
BALANCED = "local/qwen4-35b-a3b-strata"


def test_distinct_exact_identity():
    c, b = CORE_HARNESSES[COMPACT], CORE_HARNESSES[BALANCED]
    assert c.provider_model == "qwen4-35b-a3b-compact"
    assert b.provider_model == "qwen4-35b-a3b-balanced"
    assert c.resource_group == b.resource_group == "x1-370-shared"
    assert DEFAULT_FAMILY[COMPACT] == "reasoning"
    assert match_core_harness(COMPACT, c.provider_model, "qwen") is c
    with pytest.raises(ValueError):
        match_core_harness(COMPACT, b.provider_model, "qwen")
    with pytest.raises(ValueError):
        match_core_harness(BALANCED, c.provider_model, "qwen")
    with pytest.raises(ValueError):
        match_core_harness("unknown", c.provider_model, "qwen")


def test_selection_requires_fresh_allowed_exact_projection():
    p = projected(COMPACT, BALANCED)
    assert plan_core_endpoint(p, task_family="reasoning",
        allowed_aliases=[COMPACT, BALANCED], requested_alias=COMPACT).alias == COMPACT
    assert plan_core_endpoint(p, task_family="reasoning",
        allowed_aliases=[COMPACT, BALANCED]).alias == BALANCED
    assert plan_core_endpoint(p, task_family="reasoning",
        allowed_aliases=[BALANCED], requested_alias=COMPACT) is None
    assert plan_core_endpoint(p, task_family="reasoning",
        allowed_aliases=[COMPACT], busy_groups=["x1-370-shared"]) is None
    p.expires_at_ms = 1
    assert plan_core_endpoint(p, task_family="reasoning",
        allowed_aliases=[COMPACT]) is None


def test_benchmark_context_does_not_raise_policy_ceiling():
    p = projected(COMPACT)
    model = p.providers[0]["models"][0]
    model["context_window"] = 1048576
    assert resolve_projected_endpoint(p, COMPACT).context_window == 262144
    model["context_window"] = 4096
    assert resolve_projected_endpoint(p, COMPACT).context_window == 4096
    model["provider_model"] = "qwen4-35b-a3b-balanced"
    with pytest.raises(ValueError):
        resolve_projected_endpoint(p, COMPACT)
