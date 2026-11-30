"""Hermetic coverage for the pure diagnostic-result aggregation helper.

``assistx.diagnosis_engine.diagnose_incident`` folds an incident plus an
in-memory fleet snapshot into an explainable, bounded diagnosis. It performs no
I/O (no Neo4j, LLM, probes, or network), so these tests use only plain dicts and
lists and assert on the aggregated evidence, confidence, and recovery envelope.
"""
from __future__ import annotations

from copy import deepcopy

from assistx.diagnosis_engine import diagnose_incident


def _incident(**overrides: object) -> dict[str, object]:
    incident: dict[str, object] = {
        "incident_key": "node-a:offline",
        "node_id": "node-a",
        "incident_type": "node_offline",
        "detail": "service probe failed",
    }
    incident.update(overrides)
    return incident


def _snapshot(node: dict[str, object] | None = None) -> dict[str, object]:
    return {"nodes": [] if node is None else [node]}


def test_missing_evidence_aggregation_lowers_confidence_and_lists_signals() -> None:
    rich_node = {
        "hostname": "node-a",
        "service_ok": True,
        "report_fresh": True,
        "inflight_tasks": 2,
        "loaded_models": ["model-a"],
    }

    complete = diagnose_incident(_incident(), _snapshot(rich_node))
    assert complete["missing_evidence"] == []
    assert complete["confidence"] == 0.82

    sparse = diagnose_incident(
        _incident(detail=None),
        _snapshot({"hostname": "node-a", "loaded_models": []}),
    )
    assert sparse["missing_evidence"] == ["loaded_models", "incident_detail"]
    assert sparse["confidence"] < complete["confidence"]
    assert 0.2 <= sparse["confidence"] <= 0.95


def test_playbook_drives_probes_severity_and_approval() -> None:
    diagnosis = diagnose_incident(_incident(), _snapshot({"hostname": "node-a"}))

    assert diagnosis["bounded_probes"] == [
        "network_probe",
        "service_probe",
        "inventory_probe",
    ]
    recovery = diagnosis["recommended_recovery"]
    assert recovery["action"] == "restore_service"
    assert recovery["risk"] == "critical"
    assert recovery["requires_approval"] is True
    assert recovery["verify_after"] == ["service_online", "report_fresh"]
    assert recovery["rollback"] == "restore_previous_control_state"
    assert diagnosis["mutated"] is False


def test_unknown_incident_type_fails_closed_to_collect_evidence() -> None:
    diagnosis = diagnose_incident(
        _incident(incident_type="brand_new_failure"),
        _snapshot(),
    )

    assert diagnosis["bounded_probes"] == ["service_probe", "recent_failures"]
    recovery = diagnosis["recommended_recovery"]
    assert recovery["action"] == "collect_evidence"
    assert recovery["risk"] == "low"
    assert recovery["requires_approval"] is False
    assert diagnosis["hypothesis"] == (
        "The incident cannot yet be correlated with a live node report."
    )


def test_node_is_correlated_by_id_when_hostname_is_absent() -> None:
    diagnosis = diagnose_incident(
        _incident(node_id="node-b"),
        _snapshot({"id": "node-b", "loaded_models": ["model-b"]}),
    )

    loaded = next(
        row["value"]
        for row in diagnosis["evidence"]
        if row["signal"] == "loaded_models"
    )
    assert loaded == ["model-b"]
    assert "loaded_models" not in diagnosis["missing_evidence"]


def test_diagnosis_id_is_stable_and_ignore_incident_key_ordering() -> None:
    first = diagnose_incident(
        {"node_id": "n", "incident_type": "stale_report", "incident_key": "k"},
        _snapshot({"hostname": "n", "report_fresh": False}),
    )
    second = diagnose_incident(
        {"incident_key": "k", "incident_type": "stale_report", "node_id": "n"},
        _snapshot({"hostname": "n", "report_fresh": False}),
    )

    assert first["diagnosis_id"] == second["diagnosis_id"]
    assert first["diagnosis_id"].startswith("diag-")
    assert len(first["diagnosis_id"]) == len("diag-") + 20


def test_aggregation_is_pure_and_does_not_mutate_inputs() -> None:
    incident = _incident()
    snapshot = _snapshot(
        {"hostname": "node-a", "service_ok": False, "loaded_models": ["model-a"]}
    )
    incident_before, snapshot_before = deepcopy(incident), deepcopy(snapshot)

    diagnose_incident(incident, snapshot)

    assert incident == incident_before
    assert snapshot == snapshot_before
