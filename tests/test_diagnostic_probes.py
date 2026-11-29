import copy

import assistx.diagnostic_probes as probe_module
from assistx.diagnostic_probes import execute_diagnostic_probes


def test_declared_probes_execute_and_replace_estimated_confidence():
    diagnosis = {
        "node_id": "node-a",
        "model_id": "model-a",
        "incident_type": "high_latency",
        "bounded_probes": ["service_probe", "inventory_probe", "capacity_probe", "canary_inference"],
        "confidence": 0.2,
    }
    snapshot = {
        "nodes": [{
            "hostname": "node-a",
            "report_fresh": True,
            "loaded_models": ["model-a"],
            "inflight_tasks": 0,
            "max_concurrent": 2,
        }]
    }

    result = execute_diagnostic_probes(
        diagnosis,
        snapshot,
        service_probe=lambda _: {"ok": True, "response_ms": 4},
        canary_probe=lambda _node, model: {"ok": model == "model-a", "latency_ms": 10},
    )

    assert result["evidence_status"] == "measured"
    assert result["probe_summary"] == {
        "requested": 4,
        "completed": 4,
        "successful": 4,
        "deadline_seconds": 20.0,
    }
    assert result["confidence"] > diagnosis["confidence"]
    assert result["mutated"] is False


def test_unavailable_probe_adapter_lowers_evidence_coverage():
    result = execute_diagnostic_probes(
        {"node_id": "node-a", "bounded_probes": ["unknown_probe"]},
        {"nodes": [{"hostname": "node-a"}]},
        service_probe=lambda _: {"ok": True},
    )

    assert result["probe_summary"]["completed"] == 0
    assert result["confidence"] < 0.5


def test_deadline_skips_remaining_probes_without_invoking_them(monkeypatch):
    clock = iter([0.0, 0.0, 21.0, 21.0])
    monkeypatch.setattr(probe_module.time, "monotonic", lambda: next(clock))
    seen = []

    def service_probe(node):
        seen.append(node)
        return {"ok": True, "response_ms": 4}

    diagnosis = {
        "node_id": "node-a",
        "bounded_probes": ["service_probe", "agent_heartbeat", "capacity_probe"],
    }
    result = execute_diagnostic_probes(
        diagnosis,
        {"nodes": [{"hostname": "node-a"}]},
        service_probe=service_probe,
    )

    assert seen == [{"hostname": "node-a"}]
    assert result["probe_results"] == [
        {"probe": "service_probe", "ok": True, "response_ms": 4},
        {"probe": "agent_heartbeat", "ok": False, "reason": "diagnostic_deadline_exceeded"},
        {"probe": "capacity_probe", "ok": False, "reason": "diagnostic_deadline_exceeded"},
    ]
    assert result["probe_summary"] == {
        "requested": 3,
        "completed": 3,
        "successful": 1,
        "deadline_seconds": 20.0,
    }
    assert result["confidence"] == 0.77
    assert result["mutated"] is False


def test_probe_aliases_and_node_id_fallback_report_each_branch():
    evidence = [{"kind": "5xx", "count": 9}]
    diagnosis = {
        "node_id": "node-b",
        "incident_type": "high_failure_rate",
        "evidence": evidence,
        "bounded_probes": [
            "network_probe",
            "model_inventory",
            "agent_heartbeat",
            "capacity_probe",
            "recent_failures",
            "canary_inference",
        ],
    }
    node = {
        "id": "node-b",
        "report_fresh": False,
        "loaded_models": ["m1"],
        "available_models": ["m2"],
        "last_seen_ago_sec": 12,
        "max_concurrent": 1,
        "inflight_tasks": 1,
    }
    seen = []

    def service_probe(value):
        seen.append(value)
        return {"ok": True}

    result = execute_diagnostic_probes(
        diagnosis,
        {"nodes": [node]},
        service_probe=service_probe,
    )

    assert seen == [node]
    assert result["probe_results"] == [
        {"probe": "network_probe", "ok": True},
        {
            "probe": "model_inventory",
            "ok": False,
            "loaded_models": ["m1"],
            "available_models": ["m2"],
            "reason": "inventory_report_stale",
        },
        {"probe": "agent_heartbeat", "ok": True, "last_seen_ago_sec": 12, "reason": ""},
        {
            "probe": "capacity_probe",
            "ok": False,
            "inflight": 1,
            "capacity": 1,
            "reason": "node_at_capacity",
        },
        {
            "probe": "recent_failures",
            "ok": False,
            "incident_evidence": evidence,
            "reason": "failure_rate_incident_active",
        },
        {"probe": "canary_inference", "ok": False, "reason": "probe_adapter_unavailable"},
    ]
    assert result["probe_summary"] == {
        "requested": 6,
        "completed": 5,
        "successful": 2,
        "deadline_seconds": 20.0,
    }


def test_empty_allowlist_stays_at_confidence_floor_and_preserves_input():
    diagnosis = {"node_id": "node-a", "bounded_probes": [], "incident_type": "latency"}
    original = copy.deepcopy(diagnosis)

    result = execute_diagnostic_probes(
        diagnosis,
        {"nodes": None},
        service_probe=lambda _: {"ok": True},
    )

    assert diagnosis == original
    assert result["probe_results"] == []
    assert result["probe_summary"] == {
        "requested": 0,
        "completed": 0,
        "successful": 0,
        "deadline_seconds": 20.0,
    }
    assert result["confidence"] == 0.25
    assert result["incident_type"] == "latency"


def test_agent_heartbeat_without_age_fails_closed():
    result = execute_diagnostic_probes(
        {"node_id": "node-a", "bounded_probes": ["agent_heartbeat", "recent_failures"]},
        {"nodes": [{"hostname": "node-a"}]},
        service_probe=lambda _: {"ok": True},
    )

    assert result["probe_results"] == [
        {
            "probe": "agent_heartbeat",
            "ok": False,
            "last_seen_ago_sec": None,
            "reason": "agent_heartbeat_stale",
        },
        {"probe": "recent_failures", "ok": True, "incident_evidence": [], "reason": ""},
    ]
    assert result["probe_summary"]["successful"] == 1
