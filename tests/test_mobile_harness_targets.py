import copy
import json
import time
import pytest
from assistx.core_endpoint_harnesses import CORE_HARNESSES
from assistx.mobile_harness_targets import candidates, resolve_mobile_harness_target, public_candidate

SECRET = "s" * 64
INKLING = "local/inkling-2-mini"
XWING = "local/xwing-inkling-2-mini"


def projection(*aliases):
    now = int(time.time() * 1000)
    providers = []
    for alias in aliases:
        policy = CORE_HARNESSES[alias]
        providers.append({"node_id": policy.node_id, "runtime_instance_id": "private-" + alias,
                          "parallel_slots": 1, "enabled": True, "allow_agent_runtime": True,
                          "models": [{"alias": alias, "provider_model": policy.provider_model,
                                      "model_instance_id": "instance-" + alias,
                                      "artifact_fingerprint": "sha256:" + "a" * 64,
                                      "context_window": policy.context_ceiling,
                                      "capabilities": ["chat", "local_only"]}]})
    return {"generation": 7, "generated_at_ms": now - 1000,
            "expires_at_ms": now + 60000, "providers": providers}


def resolve(p, target, **overrides):
    return resolve_mobile_harness_target(p, **{
        "model_handle": target.model_handle, "target_handle": target.target_handle,
        "handle_secret": SECRET, **overrides})


@pytest.mark.parametrize("alias", CORE_HARNESSES)
def test_exact_five_core_bindings(alias):
    p = projection(alias)
    target, = candidates(p, handle_secret=SECRET)
    assert resolve(p, target).endpoint.alias == alias
    assert target.endpoint.policy == CORE_HARNESSES[alias]
    assert target.generation == 7
    safe = public_candidate(target)
    assert set(safe) == {"target_handle", "model_handle", "profile", "state"}
    assert safe["state"] == "candidate"
    assert "private-" not in json.dumps(safe)
    assert "sha256:" not in json.dumps(safe)


def test_same_artifact_different_hosts_never_substitute():
    p = projection(INKLING, XWING)
    a, b = candidates(p, handle_secret=SECRET)
    assert a.model_handle == b.model_handle
    assert a.target_handle != b.target_handle
    assert resolve(p, b).endpoint.alias == XWING
    p["providers"].pop()
    with pytest.raises(ValueError, match="unavailable"):
        resolve(p, b)
    assert resolve(p, a).endpoint.alias == INKLING


@pytest.mark.parametrize("field,value", [
    ("runtime_instance_id", "replaced-runtime"),
    ("node_id", "wrong-node"),
    ("parallel_slots", 0),
    ("enabled", False),
    ("allow_agent_runtime", False),
])
def test_runtime_change_invalidates_old_selection(field, value):
    p = projection(INKLING)
    target, = candidates(p, handle_secret=SECRET)
    p["providers"][0][field] = value
    with pytest.raises(ValueError):
        resolve(p, target)


@pytest.mark.parametrize("field,value", [
    ("artifact_fingerprint", "sha256:" + "b" * 64),
    ("model_instance_id", "new-instance"),
    ("provider_model", "wrong-model"),
    ("capabilities", ["chat"]),
])
def test_artifact_instance_or_model_change(field, value):
    p = projection(INKLING)
    target, = candidates(p, handle_secret=SECRET)
    p["providers"][0]["models"][0][field] = value
    with pytest.raises(ValueError):
        resolve(p, target)


def test_duplicate_alias_and_expired_projection():
    p = projection(INKLING)
    target, = candidates(p, handle_secret=SECRET)
    p["providers"].append(copy.deepcopy(p["providers"][0]))
    assert candidates(p, handle_secret=SECRET) == ()
    p["providers"].pop()
    p["expires_at_ms"] = 1
    with pytest.raises(ValueError, match="stale"):
        resolve(p, target)


def test_wrong_model_secret_and_missing_target_fail_closed():
    p = projection(INKLING)
    target, = candidates(p, handle_secret=SECRET)
    for override in ({"model_handle": "model:v1:" + "b" * 32},
                     {"handle_secret": "t" * 64},
                     {"target_handle": ""}, {"handle_secret": ""}):
        with pytest.raises(ValueError):
            resolve(p, target, **override)


def test_generation_refresh_does_not_grant_effect_authority():
    p = projection(INKLING)
    target, = candidates(p, handle_secret=SECRET)
    p["generation"] = 8
    refreshed = resolve(p, target)
    assert refreshed.generation == 8
    assert refreshed.target_handle == target.target_handle
