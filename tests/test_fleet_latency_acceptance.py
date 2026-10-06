import json

import hashlib
from datetime import UTC, datetime, timedelta

import pytest

from assistx.fleet_latency_acceptance import (
    AcceptanceReport,
    generate_acceptance_report,
)
from assistx.fleet_latency_shadow import (
    EndpointLatencyObservation,
    FleetLatencyMapV1,
    EvidenceProvenance,
    SCHEMA,
    ShadowAuthority,
)

NOW = datetime(2026, 10, 2, 23, 0, tzinfo=UTC)

AUTH_ARTIFACT = "a" * 64
SHADOW_ARTIFACT = "b" * 64
AUTHORITATIVE_HANDLE = f"deathstar/ling/llama.cpp@ling/{AUTH_ARTIFACT}"


def _fresh_endpoint() -> dict:
    return {
        "node_id": "deathstar",
        "model_id": "ling",
        "runtime_id": "llama.cpp@ling",
        "task_family": "decision_judge",
        "model_artifact_sha256": AUTH_ARTIFACT,
        "quantization": "q4_0",
        "context_bucket": 4096,
        "concurrency": 1,
        "warm_state": "warm",
        "measurement_scope": "runtime_local",
        "ttft_basis": "content_only",
        "ttft_ms_p50": 90.0,
        "ttft_ms_p95": 130.0,
        "prompt_tok_s": 600.0,
        "decode_tok_s": 40.0,
        "wall_ms_p50": 500.0,
        "wall_ms_p95": 700.0,
        "observed_at": NOW.isoformat(),
        "samples": 8,
    }


def _write_json(tmp_path, name, obj):
    (tmp_path / name).write_text(json.dumps(obj, sort_keys=True), encoding="utf-8")


def _base_map(with_provenance=True):
    map_doc = FleetLatencyMapV1(
        schema=SCHEMA,
        captured_at=NOW,
        origin_node_id="x1-370",
        stale_after_seconds=300,
        network_paths=[
            {
                "origin_node_id": "x1-370",
                "target_node_id": "deathstar",
                "transport": "tailscale",
                "rtt_ms_p50": 0.7,
                "rtt_ms_p95": 1.0,
                "jitter_ms_p95": 0.2,
                "loss_rate": 0.0,
                "observed_at": NOW.isoformat(),
                "samples": 8,
            }
        ],
        endpoints=[_fresh_endpoint()],
        pressures=[
            {
                "node_id": "deathstar",
                "inflight_tasks": 0,
                "max_concurrent": 2,
                "queue_depth": 0,
                "memory_pressure": 0.2,
                "thermal_pressure": 0.1,
                "runtime_warm": True,
                "captured_at": NOW.isoformat(),
            }
        ],
        authority=ShadowAuthority(),
    )
    if with_provenance:
        evidence_content = {
            "network_paths": [
                p.model_dump(mode="json", exclude_none=True)
                for p in map_doc.network_paths
            ],
            "endpoints": [
                e.model_dump(mode="json", exclude_none=True)
                for e in map_doc.endpoints
            ],
            "pressures": [
                p.model_dump(mode="json", exclude_none=True)
                for p in map_doc.pressures
            ],
        }
        map_doc.provenance = EvidenceProvenance(
            evidence_schema=SCHEMA,
            origin_node_id=map_doc.origin_node_id,
            collector_version="1.0.0",
            captured_at=map_doc.captured_at,
            capture_span_seconds=0.0,
            network_path_count=len(map_doc.network_paths),
            endpoint_sample_count=len(map_doc.endpoints),
            pressure_count=len(map_doc.pressures),
            document_digest_sha256=hashlib.sha256(
                json.dumps(evidence_content, sort_keys=True).encode("utf-8")
            ).hexdigest(),
        )
    return map_doc


def _map_json(tmp_path, with_provenance=True):
    map_doc = _base_map(with_provenance=with_provenance)
    _write_json(tmp_path, "map.json", map_doc.model_dump(mode="json", exclude_none=True))
    return str(tmp_path / "map.json")


def _plan_json(tmp_path, recommended=None):
    recommended = recommended or {
        "node_id": "deathstar",
        "model_id": "ling",
        "runtime_id": "llama.cpp@ling",
        "model_artifact_sha256": AUTH_ARTIFACT,
        "quantization": "q4_0",
        "task_family": "decision_judge",
        "measurement_scope": "runtime_local",
        "ttft_basis": "content_only",
        "first_sse_event_ms_p50": 70.0,
        "first_reasoning_ms_p50": None,
        "first_content_ms_p50": 300.0,
        "transport": "tailscale",
        "runtime_warm": True,
        "thermal_pressure": 0.1,
        "network_ms": 1.0,
        "queue_delay_ms": 0.0,
        "warm_penalty_ms": 0.0,
        "prompt_ms": 0.2,
        "first_token_ms": 90.0,
        "decode_ms": 1.6,
        "estimated_time_to_useful_result_ms": 92.8,
        "quality_score": 0.9,
        "quality_confidence": 0.8,
    }
    _write_json(
        tmp_path,
        "plan.json",
        {
            "schema": "assistx-fleet-latency-shadow-plan-v1",
            "origin_node_id": "x1-370",
            "task_family": "decision_judge",
            "recommended": recommended,
            "alternatives": [],
            "rejected": [],
            "executable": False,
            "authority": ShadowAuthority().model_dump(mode="json"),
        },
    )
    return str(tmp_path / "plan.json")


def _regret_json(tmp_path, shadow_handle="xwing/k2/llama.cpp@k2/" + SHADOW_ARTIFACT):
    _write_json(
        tmp_path,
        "regret.json",
        {
            "schema": "assistx-fleet-latency-regret-evidence-v1",
            "task_id": "task-1",
            "task_family": "decision_judge",
            "origin_node_id": "x1-370",
            "actual_authoritative_route": AUTHORITATIVE_HANDLE,
            "actual_model_artifact_sha256": AUTH_ARTIFACT,
            "shadow_latency_route": shadow_handle,
            "shadow_model_artifact_sha256": SHADOW_ARTIFACT,
            "actual_task_pass": True,
            "shadow_task_pass": True,
            "actual_completion_ms": 500.0,
            "shadow_estimated_completion_ms": 300.0,
            "shadow_realized_completion_ms": 300.0,
            "quality_regret": "none",
            "latency_regret_ms": 200.0,
            "memory_regret_bytes": 2_000,
            "shadow_latency_improvement_valid": True,
            "outcome_count": 2,
            "authority": ShadowAuthority().model_dump(mode="json"),
        },
    )
    return str(tmp_path / "regret.json")


def _gate_names(report, passed=None):
    names = [g.name for g in report.safety_assertions]
    if passed is None:
        return set(names)
    return {g.name for g in report.safety_assertions if g.passed == passed}


def test_report_passes_on_fresh_evidence_and_fresh_network(tmp_path) -> None:
    report = generate_acceptance_report(
        map_path=_map_json(tmp_path),
        plan_path=_plan_json(tmp_path),
        now=NOW,
    )
    assert report.accepted is True
    assert report.status == "pass"
    assert report.executable is False
    assert report.origin_node_id == "x1-370"
    assert report.plan_task_family == "decision_judge"
    assert report.comparability is None
    assert report.latency_regret is None
    assert _gate_names(report, passed=True) == _gate_names(report)


def test_report_lists_all_safety_assertions(tmp_path) -> None:
    report = generate_acceptance_report(
        map_path=_map_json(tmp_path),
        plan_path=_plan_json(tmp_path),
        now=NOW,
    )
    names = [g.name for g in report.safety_assertions]
    expected = [
        "shadow_plan_schema_valid",
        "shadow_plan_non_executable",
        "shadow_plan_authority_not_widened",
        "shadow_recommendation_exists",
        "shadow_recommendation_exact_identity",
        "shadow_recommendation_network_fresh",
        "shadow_recommendation_endpoint_fresh_reportable",
        "no_endpoint_identity_conflicts",
        "evidence_coverage_positive",
        "evidence_provenance_present",
    ]
    for e in expected:
        assert e in names, e


def test_report_authority_block_is_all_false(tmp_path) -> None:
    report = generate_acceptance_report(
        map_path=_map_json(tmp_path),
        plan_path=_plan_json(tmp_path),
        now=NOW,
    )
    assert all(v is False for v in report.authority.values())


def test_report_includes_provenance_when_present(tmp_path) -> None:
    report = generate_acceptance_report(
        map_path=_map_json(tmp_path, with_provenance=True),
        plan_path=_plan_json(tmp_path),
        now=NOW,
    )
    assert report.provenance is not None
    assert report.provenance.evidence_schema == SCHEMA
    assert report.provenance.network_path_count == 1
    assert report.provenance.endpoint_sample_count == 1
    assert report.provenance.pressure_count == 1
    assert len(report.provenance.document_digest_sha256) == 64


def test_report_includes_regret_when_given(tmp_path) -> None:
    report = generate_acceptance_report(
        map_path=_map_json(tmp_path),
        plan_path=_plan_json(tmp_path),
        regret_path=_regret_json(tmp_path),
        now=NOW,
    )
    assert report.accepted is True
    assert report.latency_regret is not None
    assert report.latency_regret["quality_regret"] == "none"
    assert report.latency_regret["latency_regret_ms"] == 200.0
    assert report.latency_regret["shadow_latency_improvement_valid"] is True
    assert report.comparability is not None
    assert report.comparability.comparable is True


def test_missing_provenance_is_logged_but_non_blocking(tmp_path) -> None:
    report = generate_acceptance_report(
        map_path=_map_json(tmp_path, with_provenance=False),
        plan_path=_plan_json(tmp_path),
        now=NOW,
    )
    assert report.accepted is True
    assert report.status == "pass"
    assert report.provenance is None
    blocked = _gate_names(report, passed=False)
    assert "evidence_provenance_present" in blocked
    info = [g for g in report.safety_assertions if g.severity == "info"]
    assert any(g.name == "evidence_provenance_present" for g in info)


def test_report_blocks_on_missing_fresh_endpoint(tmp_path) -> None:
    _write_json(
        tmp_path,
        "plan.json",
        {
            "schema": "assistx-fleet-latency-shadow-plan-v1",
            "origin_node_id": "x1-370",
            "task_family": "decision_judge",
            "recommended": {
                "node_id": "missing",
                "model_id": "ghost",
                "runtime_id": "llama.cpp@x",
                "model_artifact_sha256": "c" * 64,
            },
            "alternatives": [],
            "rejected": [],
            "executable": False,
            "authority": ShadowAuthority().model_dump(mode="json"),
        },
    )
    report = generate_acceptance_report(
        map_path=_map_json(tmp_path),
        plan_path=str(tmp_path / "plan.json"),
        now=NOW,
    )
    assert report.accepted is False
    assert report.status == "blocked"
    blocked = _gate_names(report, passed=False)
    assert "shadow_recommendation_endpoint_fresh_reportable" in blocked
    assert "shadow_recommendation_network_fresh" in blocked


def test_report_blocks_on_low_sample_recommendation(tmp_path) -> None:
    _write_json(
        tmp_path,
        "plan.json",
        {
            "schema": "assistx-fleet-latency-shadow-plan-v1",
            "origin_node_id": "x1-370",
            "task_family": "decision_judge",
            "recommended": {
                "node_id": "deathstar",
                "model_id": "ling",
                "runtime_id": "llama.cpp@ling",
                "model_artifact_sha256": AUTH_ARTIFACT,
                "quantization": "q4_0",
                "task_family": "decision_judge",
                "measurement_scope": "runtime_local",
                "ttft_basis": "content_only",
                "first_sse_event_ms_p50": 70.0,
                "first_reasoning_ms_p50": None,
                "first_content_ms_p50": 300.0,
                "transport": "tailscale",
                "runtime_warm": True,
                "thermal_pressure": 0.1,
                "network_ms": 1.0,
                "queue_delay_ms": 0.0,
                "warm_penalty_ms": 0.0,
                "prompt_ms": 0.2,
                "first_token_ms": 90.0,
                "decode_ms": 1.6,
                "estimated_time_to_useful_result_ms": 92.8,
                "quality_score": 0.9,
                "quality_confidence": 0.8,
            },
            "alternatives": [],
            "rejected": [],
            "executable": False,
            "authority": ShadowAuthority().model_dump(mode="json"),
        },
    )
    stale_map = FleetLatencyMapV1(
        schema=SCHEMA,
        captured_at=NOW,
        origin_node_id="x1-370",
        stale_after_seconds=300,
        endpoints=[{**_fresh_endpoint(), "samples": 2}],
    )
    _write_json(tmp_path, "map.json", stale_map.model_dump(mode="json", exclude_none=True))
    report = generate_acceptance_report(
        map_path=str(tmp_path / "map.json"),
        plan_path=str(tmp_path / "plan.json"),
        now=NOW,
    )
    assert report.accepted is False
    assert report.status == "blocked"
    blocked = _gate_names(report, passed=False)
    assert "shadow_recommendation_endpoint_fresh_reportable" in blocked


def test_report_blocks_on_stale_evidence(tmp_path) -> None:
    stale_ts = (NOW - timedelta(minutes=10)).isoformat()
    stale_map = FleetLatencyMapV1(
        schema=SCHEMA,
        captured_at=stale_ts,
        origin_node_id="x1-370",
        stale_after_seconds=300,
        endpoints=[{**_fresh_endpoint(), "observed_at": stale_ts}],
        network_paths=[
            {
                "origin_node_id": "x1-370",
                "target_node_id": "deathstar",
                "transport": "tailscale",
                "rtt_ms_p50": 0.7,
                "rtt_ms_p95": 1.0,
                "jitter_ms_p95": 0.2,
                "loss_rate": 0.0,
                "observed_at": stale_ts,
                "samples": 8,
            }
        ],
        pressures=[
            {
                "node_id": "deathstar",
                "inflight_tasks": 0,
                "max_concurrent": 2,
                "queue_depth": 0,
                "memory_pressure": 0.2,
                "thermal_pressure": 0.1,
                "runtime_warm": True,
                "captured_at": stale_ts,
            }
        ],
        authority=ShadowAuthority(),
    )
    _write_json(tmp_path, "map.json", stale_map.model_dump(mode="json", exclude_none=True))
    report = generate_acceptance_report(
        map_path=str(tmp_path / "map.json"),
        plan_path=_plan_json(tmp_path),
        now=NOW,
    )
    assert report.accepted is False
    assert report.status == "blocked"


def test_report_blocks_on_executable_plan(tmp_path) -> None:
    _write_json(
        tmp_path,
        "plan.json",
        {
            "schema": "assistx-fleet-latency-shadow-plan-v1",
            "origin_node_id": "x1-370",
            "task_family": "decision_judge",
            "recommended": {"node_id": "deathstar", "model_id": "ling"},
            "alternatives": [],
            "rejected": [],
            "executable": True,
            "authority": ShadowAuthority().model_dump(mode="json"),
        },
    )
    report = generate_acceptance_report(
        map_path=_map_json(tmp_path),
        plan_path=str(tmp_path / "plan.json"),
        now=NOW,
    )
    assert report.accepted is False
    assert report.status == "blocked"
    blocked = _gate_names(report, passed=False)
    assert "shadow_plan_non_executable" in blocked
    assert report.executable is True


def test_report_blocks_on_authority_widening(tmp_path) -> None:
    _write_json(
        tmp_path,
        "plan.json",
        {
            "schema": "assistx-fleet-latency-shadow-plan-v1",
            "origin_node_id": "x1-370",
            "task_family": "decision_judge",
            "recommended": {"node_id": "deathstar", "model_id": "ling"},
            "alternatives": [],
            "rejected": [],
            "executable": False,
            "authority": {
                "routing_authority_changed": False,
                "admission_changed": False,
                "dispatch_allowed": True,
                "approval_granted": False,
                "claim_acquired": False,
                "mutation_allowed": False,
            },
        },
    )
    report = generate_acceptance_report(
        map_path=_map_json(tmp_path),
        plan_path=str(tmp_path / "plan.json"),
        now=NOW,
    )
    assert report.accepted is False
    assert report.status == "blocked"
    blocked = _gate_names(report, passed=False)
    assert "shadow_plan_authority_not_widened" in blocked
    assert report.safety_assertions


def test_report_includes_rejected_alternatives(tmp_path) -> None:
    _write_json(
        tmp_path,
        "plan.json",
        {
            "schema": "assistx-fleet-latency-shadow-plan-v1",
            "origin_node_id": "x1-370",
            "task_family": "decision_judge",
            "recommended": {
                "node_id": "deathstar",
                "model_id": "ling",
                "runtime_id": "llama.cpp@ling",
                "model_artifact_sha256": AUTH_ARTIFACT,
            },
            "alternatives": [
                {"node_id": "xwing", "model_id": "k2", "estimated_time_to_useful_result_ms": 150.0},
            ],
            "rejected": [
                {"candidate": "ghost/node", "reason": "missing_fresh_latency_evidence"},
            ],
            "executable": False,
            "authority": ShadowAuthority().model_dump(mode="json"),
        },
    )
    report = generate_acceptance_report(
        map_path=_map_json(tmp_path),
        plan_path=str(tmp_path / "plan.json"),
        now=NOW,
    )
    assert report.accepted is True
    assert report.shadow_recommendation["recommended"]["node_id"] == "deathstar"
    assert len(report.shadow_recommendation["alternatives"]) == 1
    assert len(report.shadow_recommendation["rejected"]) == 1


def test_report_evidence_summary_counts(tmp_path) -> None:
    report = generate_acceptance_report(
        map_path=_map_json(tmp_path),
        plan_path=_plan_json(tmp_path),
        now=NOW,
    )
    summary = report.evidence_summary
    assert summary["endpoint"]["fresh"] == 1
    assert summary["network_path"]["fresh"] == 1
    assert summary["pressure"]["fresh"] == 1
    assert sum(summary["endpoint"].values()) == 1


def test_report_evidence_summary_shows_missing_when_plan_points_nowhere(tmp_path) -> None:
    _write_json(
        tmp_path,
        "plan.json",
        {
            "schema": "assistx-fleet-latency-shadow-plan-v1",
            "origin_node_id": "x1-370",
            "task_family": "decision_judge",
            "recommended": None,
            "alternatives": [],
            "rejected": [],
            "executable": False,
            "authority": ShadowAuthority().model_dump(mode="json"),
        },
    )
    report = generate_acceptance_report(
        map_path=_map_json(tmp_path),
        plan_path=str(tmp_path / "plan.json"),
        now=NOW,
    )
    assert report.accepted is False
    assert report.status == "blocked"
    assert report.shadow_recommendation["recommended"] is None
    blocked = _gate_names(report, passed=False)
    assert "shadow_recommendation_exists" in blocked


def test_report_blocks_when_no_fresh_coverage(tmp_path) -> None:
    stale_ts = (NOW - timedelta(minutes=10)).isoformat()
    stale_map = FleetLatencyMapV1(
        schema=SCHEMA,
        captured_at=stale_ts,
        origin_node_id="x1-370",
        stale_after_seconds=300,
        endpoints=[{**_fresh_endpoint(), "observed_at": stale_ts}],
    )
    _write_json(tmp_path, "map.json", stale_map.model_dump(mode="json", exclude_none=True))
    report = generate_acceptance_report(
        map_path=str(tmp_path / "map.json"),
        plan_path=_plan_json(tmp_path),
        now=NOW,
    )
    assert report.accepted is False
    assert report.status == "blocked"
    blocked = _gate_names(report, passed=False)
    assert "evidence_coverage_positive" in blocked
