"""Node/model comparability for fleet latency shadow evidence.

Two endpoint observations are comparable for head-to-head ranking only when they
measure the same workload: same task family, context bucket and measurement
scope (and when both carry an artifact hash, the hash must agree). Node, model,
runtime and quantization are allowed to differ across alternatives.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel

from .fleet_latency_shadow import EndpointLatencyObservation, FleetLatencyMapV1


@dataclass(frozen=True)
class EndpointIdentity:
    """The full identity used by _endpoint_for to match evidence for one candidate."""

    node_id: str
    model_id: str
    runtime_id: str
    model_artifact_sha256: str | None
    quantization: str | None
    task_family: str
    context_bucket: int
    measurement_scope: str
    measurement_origin_node_id: str | None

    @property
    def handle(self) -> str:
        return "/".join(
            str(v or "") for v in (self.node_id, self.model_id, self.runtime_id, self.model_artifact_sha256 or "")
        )


@dataclass(frozen=True)
class EndpointComparabilityKey:
    """Keys that must agree for two observations to be compared as alternatives."""

    task_family: str
    context_bucket: int
    measurement_scope: str
    measurement_origin_node_id: str | None

    @classmethod
    def from_observation(cls, obs: EndpointLatencyObservation) -> "EndpointComparabilityKey":
        return cls(
            task_family=obs.task_family,
            context_bucket=obs.context_bucket,
            measurement_scope=obs.measurement_scope,
            measurement_origin_node_id=obs.measurement_origin_node_id,
        )


class EndpointIdentityCollision(ValueError):
    """Two observations claim the same full identity but carry different content."""


class EndpointComparabilityReport(BaseModel):
    observable_a_node_id: str
    observable_a_model_id: str
    observable_b_node_id: str
    observable_b_model_id: str
    comparable: bool
    comparable_keys: list[str]
    differing_keys: list[str]
    artifact_hash: str | None = None


def endpoint_identity(observation: EndpointLatencyObservation) -> EndpointIdentity:
    return EndpointIdentity(
        node_id=observation.node_id,
        model_id=observation.model_id,
        runtime_id=observation.runtime_id,
        model_artifact_sha256=observation.model_artifact_sha256,
        quantization=observation.quantization,
        task_family=observation.task_family,
        context_bucket=observation.context_bucket,
        measurement_scope=observation.measurement_scope,
        measurement_origin_node_id=observation.measurement_origin_node_id,
    )


def endpoint_comparability_key(observation: EndpointLatencyObservation) -> EndpointComparabilityKey:
    return EndpointComparabilityKey.from_observation(observation)


def endpoint_observations_comparable(
    obs_a: EndpointLatencyObservation,
    obs_b: EndpointLatencyObservation,
) -> EndpointComparabilityReport:
    key_a = endpoint_comparability_key(obs_a)
    key_b = endpoint_comparability_key(obs_b)
    artifact_match = (
        obs_a.model_artifact_sha256 is None
        or obs_b.model_artifact_sha256 is None
        or obs_a.model_artifact_sha256 == obs_b.model_artifact_sha256
    )
    comparable = (
        key_a.task_family.lower() == key_b.task_family.lower()
        and key_a.context_bucket == key_b.context_bucket
        and key_a.measurement_scope == key_b.measurement_scope
        and key_a.measurement_origin_node_id == key_b.measurement_origin_node_id
        and artifact_match
    )
    matched_keys: list[str] = []
    differing_keys: list[str] = []
    for label in ("task_family", "context_bucket", "measurement_scope", "measurement_origin_node_id"):
        a = getattr(key_a, label)
        b = getattr(key_b, label)
        if str(a or "").lower() == str(b or ""):
            matched_keys.append(label)
        else:
            differing_keys.append(label)
    if not artifact_match:
        differing_keys.append("model_artifact_sha256")
    elif obs_a.model_artifact_sha256 is not None:
        matched_keys.append("model_artifact_sha256")
    return EndpointComparabilityReport(
        observable_a_node_id=obs_a.node_id,
        observable_a_model_id=obs_a.model_id,
        observable_b_node_id=obs_b.node_id,
        observable_b_model_id=obs_b.model_id,
        comparable=comparable,
        comparable_keys=matched_keys,
        differing_keys=differing_keys,
        artifact_hash=obs_a.model_artifact_sha256 or obs_b.model_artifact_sha256 or None,
    )


def group_observations_by_full_identity(
    document: FleetLatencyMapV1,
) -> dict[str, list[EndpointLatencyObservation]]:
    """Group endpoint observations by the identity key used by _endpoint_for."""
    groups: dict[str, list[EndpointLatencyObservation]] = {}
    for ep in document.endpoints:
        groups.setdefault(endpoint_identity(ep).handle, []).append(ep)
    return groups


def check_endpoint_identity_conflicts(document: FleetLatencyMapV1) -> list[dict[str, Any]]:
    """Detect artifact drift within the same node/model/runtime slot.

    Full endpoint identity includes the artifact hash, so grouping by full
    identity cannot reveal an artifact mismatch by construction.  Conflict
    detection therefore uses the coarser runtime slot (node/model/runtime)
    and reports when that slot contains multiple non-null artifact hashes.
    Quantization and task family may legitimately differ within a slot and
    are not themselves conflicts.
    """
    groups: dict[str, list[EndpointLatencyObservation]] = {}
    for endpoint in document.endpoints:
        slot = "/".join((endpoint.node_id, endpoint.model_id, endpoint.runtime_id))
        groups.setdefault(slot, []).append(endpoint)

    conflicts: list[dict[str, Any]] = []
    for handle, obs_list in groups.items():
        hashes = {
            endpoint.model_artifact_sha256
            for endpoint in obs_list
            if endpoint.model_artifact_sha256 is not None
        }
        if len(hashes) > 1:
            conflicts.append(
                {
                    "handle": handle,
                    "type": "artifact_mismatch",
                    "distinct_hashes": sorted(hashes),
                    "row_count": len(obs_list),
                }
            )
    return conflicts
