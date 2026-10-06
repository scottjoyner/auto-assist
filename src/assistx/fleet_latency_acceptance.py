"""Machine-readable acceptance report for fleet latency shadow evidence.

Reads a latency map plus a shadow plan (and optional regret evidence) and emits
a JSON report a supervisor can inspect before any allocator change. The report
is evidence-only: it asserts the shadow path has not granted routing, admission,
dispatch, approval, claim or mutation authority, and that the recommendation is
built from fresh, reportable, comparable evidence.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, model_validator

from .fleet_latency_comparability import (
    EndpointComparabilityReport,
    check_endpoint_identity_conflicts,
    endpoint_comparability_key,
    endpoint_identity,
    endpoint_observations_comparable,
)
from .fleet_latency_shadow import (
    EndpointLatencyObservation,
    EvidenceProvenance,
    EvidenceStatus,
    FleetLatencyMapV1,
    _endpoint_for,
    _network_for,
    classify_endpoint_status,
    classify_network_path_status,
    classify_pressure_status,
)
from .fleet_latency_api import load_latency_map_file
from .fleet_latency_regret import build_latency_regret_evidence


class AcceptanceGate(BaseModel):
    name: str
    passed: bool
    severity: str = Field(default="critical", description="critical or info")
    reason: str | None = None


class AcceptanceReport(BaseModel):
    schema: str = Field(default="assistx-fleet-latency-acceptance-report-v1", frozen=True)
    status: str = Field(default="blocked", description="pass or blocked")
    generated_at: datetime
    origin_node_id: str
    plan_origin_node_id: str
    plan_task_family: str
    provenance: EvidenceProvenance | None = None
    comparability: EndpointComparabilityReport | None = None
    evidence_summary: dict[str, dict[str, int]] = Field(default_factory=dict)
    conflict_report: list[dict[str, Any]] = Field(default_factory=list)
    shadow_recommendation: dict[str, Any] = Field(default_factory=dict)
    latency_regret: dict[str, Any] | None = None
    safety_assertions: list[AcceptanceGate] = Field(default_factory=list)
    authority: dict[str, bool] = Field(default_factory=lambda: {
        "routing_authority_changed": False,
        "admission_changed": False,
        "dispatch_allowed": False,
        "approval_granted": False,
        "claim_acquired": False,
        "mutation_allowed": False,
    })
    executable: bool = Field(default=False, frozen=True)
    accepted: bool = False

    @model_validator(mode="after")
    def _compute_status(self) -> "AcceptanceReport":
        self.status = "pass" if self.accepted else "blocked"
        return self


def _load_map(path: str) -> FleetLatencyMapV1:
    return load_latency_map_file(path)


def _load_json(path: str) -> dict[str, Any]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"{path} root must be a JSON object")
    return raw


def _classify_evidence_summary(document: FleetLatencyMapV1, now: datetime) -> dict[str, dict[str, int]]:
    status_counts: dict[str, dict[str, int]] = {
        "network_path": {"fresh": 0, "stale": 0, "low_sample": 0, "missing": 0},
        "endpoint": {"fresh": 0, "stale": 0, "low_sample": 0, "missing": 0},
        "pressure": {"fresh": 0, "stale": 0, "low_sample": 0, "missing": 0},
    }
    for path in document.network_paths:
        key = classify_network_path_status(path, now=now, stale_after_seconds=document.stale_after_seconds).value
        status_counts["network_path"][key] = status_counts["network_path"].get(key, 0) + 1
    for ep in document.endpoints:
        key = classify_endpoint_status(ep, now=now, stale_after_seconds=document.stale_after_seconds).value
        status_counts["endpoint"][key] = status_counts["endpoint"].get(key, 0) + 1
    for pr in document.pressures:
        key = classify_pressure_status(pr, now=now, stale_after_seconds=document.stale_after_seconds).value
        status_counts["pressure"][key] = status_counts["pressure"].get(key, 0) + 1
    return status_counts


def _extract_authoritative_identity(handle: str) -> dict[str, Any] | None:
    parts = handle.split("/")
    if len(parts) != 4:
        return None
    node_id, model_id, runtime_id, artifact = parts
    if not all(node_id) or not all(model_id) or not all(runtime_id) or len(artifact) != 64:
        return None
    return {
        "node_id": node_id,
        "model_id": model_id,
        "runtime_id": runtime_id,
        "model_artifact_sha256": artifact,
    }


def _regret_summary(plan: dict[str, Any], regret: dict[str, Any]) -> dict[str, Any] | None:
    return {
        "actual_authoritative_route": regret.get("actual_authoritative_route"),
        "shadow_latency_route": regret.get("shadow_latency_route"),
        "quality_regret": regret.get("quality_regret"),
        "latency_regret_ms": regret.get("latency_regret_ms"),
        "memory_regret_bytes": regret.get("memory_regret_bytes"),
        "shadow_latency_improvement_valid": regret.get("shadow_latency_improvement_valid"),
    }


def generate_acceptance_report(
    *,
    map_path: str,
    plan_path: str,
    regret_path: str | None = None,
    now: datetime | None = None,
) -> AcceptanceReport:
    """Build the machine-readable acceptance report from map, plan and optional regret."""
    now = now or datetime.now(UTC)
    document = _load_map(map_path)
    plan = _load_json(plan_path)
    plan_schema = str(plan.get("schema", ""))
    plan_executable = bool(plan.get("executable", False))
    plan_authority = plan.get("authority", {}) or {}
    recommended = plan.get("recommended")
    origin_node_id = plan.get("origin_node_id", document.origin_node_id)
    task_family = str(plan.get("task_family", ""))
    provenance = document.provenance

    gates: list[AcceptanceGate] = []

    def gate(name: str, passed: bool, reason: str | None = None, severity: str = "critical") -> None:
        gates.append(AcceptanceGate(name=name, passed=passed, severity=severity, reason=reason))

    gate("shadow_plan_schema_valid", plan_schema == "assistx-fleet-latency-shadow-plan-v1",
         reason=f"unexpected plan schema: {plan_schema!r}")
    gate("shadow_plan_non_executable", not plan_executable,
         reason="shadow plan must be non-executable")
    authority_ok = (
        isinstance(plan_authority, dict)
        and set(plan_authority) == {
            "routing_authority_changed", "admission_changed", "dispatch_allowed",
            "approval_granted", "claim_acquired", "mutation_allowed",
        }
        and all(v is False for v in plan_authority.values())
    )
    gate("shadow_plan_authority_not_widened", authority_ok,
         reason="shadow plan authority must remain all-false")
    gate("shadow_recommendation_exists", recommended is not None,
         reason="shadow plan has no recommended candidate")
    has_identity = (
        isinstance(recommended, dict)
        and all(recommended.get(k) for k in ("node_id", "model_id", "runtime_id", "model_artifact_sha256"))
        and len(str(recommended.get("model_artifact_sha256", ""))) == 64
    )
    gate("shadow_recommendation_exact_identity", has_identity,
         reason="recommendation lacks node/model/runtime/artifact identity")

    recommended_net = None
    if isinstance(recommended, dict) and recommended.get("node_id"):
        recommended_net = _network_for(document, target_node_id=recommended["node_id"], now=now)
    gate("shadow_recommendation_network_fresh", recommended_net is not None,
         reason="no fresh network path to recommended node")

    recommended_endpoint = None
    if isinstance(recommended, dict):
        recommended_endpoint = _endpoint_for(
            document,
            node_id=recommended.get("node_id", ""),
            model_id=recommended.get("model_id", ""),
            task_family=task_family,
            runtime_id=(
                recommended.get("runtime_id") if recommended.get("runtime_id") is not None else None
            ),
            model_artifact_sha256=(
                recommended.get("model_artifact_sha256") if recommended.get("model_artifact_sha256") is not None else None
            ),
            quantization=(
                recommended.get("quantization") if recommended.get("quantization") is not None else None
            ),
            now=now,
        )
    endpoint_status = classify_endpoint_status(recommended_endpoint, now=now, stale_after_seconds=document.stale_after_seconds)
    gate("shadow_recommendation_endpoint_fresh_reportable", endpoint_status == EvidenceStatus.FRESH,
         reason=f"recommendation endpoint evidence is {endpoint_status.value}")

    conflicts = check_endpoint_identity_conflicts(document)
    gate("no_endpoint_identity_conflicts", len(conflicts) == 0,
         reason="endpoint observations collide on full identity")

    comparability: EndpointComparabilityReport | None = None
    if regret_path is not None:
        regret = _load_json(regret_path)
        authoritative_handle = str(regret.get("actual_authoritative_route", ""))
        authoritative_identity = _extract_authoritative_identity(authoritative_handle)
        if (
            authoritative_identity
            and isinstance(recommended, dict)
            and recommended.get("model_artifact_sha256")
            and recommended_endpoint
            and recommended_endpoint.node_id
        ):
            comparability = endpoint_observations_comparable(
                recommended_endpoint,
                EndpointLatencyObservation(
                    node_id=authoritative_identity["node_id"],
                    model_id=authoritative_identity["model_id"],
                    runtime_id=authoritative_identity["runtime_id"],
                    task_family=recommended.get("task_family", task_family),
                    model_artifact_sha256=authoritative_identity["model_artifact_sha256"],
                    quantization=recommended.get("quantization"),
                    context_bucket=recommended.get("context_bucket", 4096),
                    measurement_scope=recommended.get("measurement_scope", "runtime_local"),
                    measurement_origin_node_id=recommended.get("measurement_origin_node_id"),
                    ttft_ms_p50=1.0,
                    ttft_ms_p95=1.0,
                    prompt_tok_s=1.0,
                    decode_tok_s=1.0,
                    wall_ms_p50=1.0,
                    wall_ms_p95=1.0,
                    observed_at=now,
                ),
            )
            gate("shadow_route_comparable_to_authoritative", comparability.comparable,
                 reason=f"authoritative and shadow routes are not comparable: {comparability.differing_keys}")

    coverage = sum(
        1
        for ep in document.endpoints
        if classify_endpoint_status(ep, now=now, stale_after_seconds=document.stale_after_seconds) == EvidenceStatus.FRESH
    )
    gate("evidence_coverage_positive", coverage > 0,
         reason=f"no fresh endpoint evidence in map (fresh={coverage})")

    provenance_ok = provenance is not None or len(document.endpoints) == 0
    gate("evidence_provenance_present", provenance_ok,
         reason="evidence document has no provenance block", severity="info")

    accepted = all(
        g.passed for g in gates if g.severity == "critical"
    )
    if recommended is not None and isinstance(recommended, dict):
        shadow_recommendation = {
            "recommended": recommended,
            "alternatives": plan.get("alternatives", [])[:3],
            "rejected": plan.get("rejected", [])[:10],
        }
    else:
        shadow_recommendation = {"recommended": None, "alternatives": [], "rejected": plan.get("rejected", [])[:10]}

    latency_regret = None
    if regret_path is not None:
        try:
            regret = _load_json(regret_path)
            shadow_latency_route = str(regret.get("shadow_latency_route", ""))
            authoritative_identity_2 = _extract_authoritative_identity(
                str(regret.get("actual_authoritative_route", ""))
            ) or {}
            shadow_identity = _extract_authoritative_identity(shadow_latency_route) or {}
            if authoritative_identity_2 and shadow_identity:
                regret_evidence = build_latency_regret_evidence(
                    shadow_plan=plan,
                    authoritative_handle=(
                        f"{authoritative_identity_2['node_id']}/{authoritative_identity_2['model_id']}/"
                        f"{authoritative_identity_2['runtime_id']}/{authoritative_identity_2['model_artifact_sha256']}"
                    ),
                    outcomes=[
                        {
                            "task_id": "regret-report",
                            "task_family": task_family,
                            **authoritative_identity_2,
                            "task_pass": True,
                            "completion_ms": 0.0,
                            "replayed": False,
                        },
                        {
                            "task_id": "regret-report",
                            "task_family": task_family,
                            **shadow_identity,
                            "task_pass": True,
                            "completion_ms": 0.0,
                            "replayed": True,
                        },
                    ],
                )
                latency_regret = _regret_summary(plan, regret)
        except Exception:
            latency_regret = {"error": "regret evidence could not be parsed"}

    summary = _classify_evidence_summary(document, now)
    report = AcceptanceReport(
        generated_at=now,
        origin_node_id=origin_node_id,
        plan_origin_node_id=str(plan.get("origin_node_id", "")),
        plan_task_family=task_family,
        provenance=provenance,
        comparability=comparability,
        evidence_summary=summary,
        conflict_report=conflicts,
        shadow_recommendation=shadow_recommendation,
        latency_regret=latency_regret,
        safety_assertions=gates,
        authority={k: bool(v) for k, v in plan_authority.items()} if authority_ok else {},
        executable=plan_executable,
        accepted=accepted,
    )
    return report
