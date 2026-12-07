"""Keep the two physical Strata hosts distinct throughout native selection."""
import pytest

from assistx.core_endpoint_harnesses import (
    CORE_HARNESSES, match_core_harness, plan_core_endpoint,
    resolve_projected_endpoint,
)
from assistx.core_executor_dispatch import DEFAULT_FAMILY
from test_core_endpoint_harnesses import projected
from test_model_specific_claim_runner import fixture
from assistx.model_specific_claim_runner import run_core_claimed_task

XW = "local/xwing-qwen4-35b-a3b-strata-compact"
R9 = "local/qwen4-35b-a3b-strata-compact"
INK = "local/xwing-inkling-2-mini"


def test_exact_host_identity():
    x, r = CORE_HARNESSES[XW], CORE_HARNESSES[R9]
    assert x.node_id == "xwing"
    assert x.provider_model == "strata/qwen4-35b-a3b-compact"
    assert x.resource_group == CORE_HARNESSES[INK].resource_group
    assert x.resource_group != r.resource_group
    assert DEFAULT_FAMILY[XW] == "reasoning"
    assert match_core_harness(XW, x.provider_model, "qwen") is x
    with pytest.raises(ValueError):
        match_core_harness(XW, r.provider_model, "qwen")
    with pytest.raises(ValueError):
        match_core_harness(R9, x.provider_model, "qwen")


def test_separate_resource_fences_and_preserved_priority():
    p = projected(R9, XW)
    args = dict(task_family="reasoning", allowed_aliases=[R9, XW])
    assert plan_core_endpoint(p, **args).alias == R9
    assert plan_core_endpoint(p, busy_groups=["x1-370-shared"], **args).alias == XW
    assert plan_core_endpoint(p, busy_groups=["xwing"], **args).alias == R9
    assert plan_core_endpoint(p, busy_groups=["xwing", "x1-370-shared"], **args) is None
    assert plan_core_endpoint(p, requested_alias=XW, **args).alias == XW
    assert plan_core_endpoint(p, requested_alias=XW, busy_groups=["xwing"], **args) is None
    assert plan_core_endpoint(p, task_family="reasoning", allowed_aliases=[R9],
                              requested_alias=XW) is None


def test_wrong_host_and_context_policy():
    p = projected(XW)
    model = p.providers[0]["models"][0]
    model["context_window"] = 1048576
    assert resolve_projected_endpoint(p, XW).context_window == 65536
    model["context_window"] = 4096
    assert resolve_projected_endpoint(p, XW).context_window == 4096
    p.providers[0]["node_id"] = "x1-370"
    with pytest.raises(ValueError):
        resolve_projected_endpoint(p, XW)


def test_claim_bound_xwing_model_payload(monkeypatch):
    args, claims, active, events, calls, tools = fixture(monkeypatch)
    args.pop("model")
    args["projection"] = projected(XW)
    claims["allowed_model_aliases"] = [XW]

    def broker(token, model, payload, timeout, cid, index):
        calls.append(model)
        assert model.router_alias == XW
        assert model.projected_endpoint.policy.node_id == "xwing"
        assert payload["model"] == "strata/qwen4-35b-a3b-compact"
        return {"model": model.provider_model, "choices": [
            {"finish_reason": "stop", "message": {"role": "assistant",
             "content": '{"answer":"ok"}'}}]}

    args["broker"] = broker
    result = run_core_claimed_task(task_family="reasoning", requested_alias=XW, **args)
    assert result.status == "completed"
    assert len(calls) == 1
