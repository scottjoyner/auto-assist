"""Dependency observations must not silently relax the existing health gate."""
import pytest

from assistx import runtime


@pytest.mark.parametrize(
    "redis,neo4j,config,outbox,enforce,llm,core,overall",
    [
        ("ok", "ok", True, True, True, "down", True, False),
        ("ok", "ok", True, True, True, "ok", True, True),
        ("ok", "ok", True, True, True, "degraded", True, True),
        ("down", "ok", True, True, True, "ok", False, False),
        ("ok", "down", True, True, True, "ok", False, False),
        ("ok", "ok", False, True, True, "ok", False, False),
        ("ok", "ok", True, False, True, "ok", False, False),
        ("ok", "ok", True, False, False, "ok", True, True),
    ],
)
def test_separate_control_plane_observation(
    monkeypatch, redis, neo4j, config, outbox, enforce, llm, core, overall
):
    monkeypatch.setattr(runtime, "build_runtime_configuration", lambda: {"ok": config})
    monkeypatch.setattr(runtime, "_check_redis", lambda: {"status": redis})
    monkeypatch.setattr(runtime, "_check_neo4j", lambda: {"status": neo4j})
    monkeypatch.setattr(runtime, "_check_outbox", lambda: {
        "ok": outbox, "readiness_enforced": enforce,
    })
    calls = []

    def probe_llm():
        calls.append(True)
        return {"status": llm, "inference_admitted": False, "completion_verified": False}

    monkeypatch.setattr(runtime, "_check_llm", probe_llm)
    payload = runtime.build_runtime_health()
    assert calls == [True]
    assert payload["ok"] is overall
    assert payload["status"] == ("ok" if overall else "degraded")
    assert payload["llm_health_gate_ok"] is (llm in {"ok", "degraded"})
    assert payload["control_plane_observation"] == {
        "ok": core,
        "checks": {
            "redis": redis == "ok",
            "neo4j": neo4j == "ok",
            "configuration": config,
            "outbox_readiness": outbox or not enforce,
        },
        "scope": "dependency_health_only",
        "production_admission": False,
        "deployment_authorized": False,
    }
    assert payload["dependencies"]["llm"]["inference_admitted"] is False
    assert payload["dependencies"]["llm"]["completion_verified"] is False
