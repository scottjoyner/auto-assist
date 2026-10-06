import pytest
from datetime import datetime

from assistx.fleet_latency_comparability import (
    EndpointComparabilityReport,
    EndpointComparabilityKey,
    EndpointIdentity,
    EndpointIdentityCollision,
    check_endpoint_identity_conflicts,
    endpoint_comparability_key,
    endpoint_identity,
    endpoint_observations_comparable,
    group_observations_by_full_identity,
)
from assistx.fleet_latency_shadow import EndpointLatencyObservation, FleetLatencyMapV1, SCHEMA


NOW = datetime(2026, 10, 2, 23, 0, tzinfo=datetime.now().astimezone().tzinfo)


def _endpoint(
    node: str = "deathstar",
    model: str = "k2",
    runtime: str = "llama.cpp@k2",
    artifact: str = "b" * 64,
    quantization: str = "q4_0",
    task_family: str = "decision_judge",
    context_bucket: int = 4096,
    scope: str = "runtime_local",
) -> EndpointLatencyObservation:
    return EndpointLatencyObservation(
        node_id=node,
        model_id=model,
        runtime_id=runtime,
        task_family=task_family,
        model_artifact_sha256=artifact,
        quantization=quantization,
        context_bucket=context_bucket,
        measurement_scope=scope,
        measurement_origin_node_id=("x1-370" if scope == "end_to_end" else None),
        ttft_ms_p50=60.0,
        ttft_ms_p95=90.0,
        prompt_tok_s=800.0,
        decode_tok_s=60.0,
        wall_ms_p50=350.0,
        wall_ms_p95=500.0,
        observed_at=NOW,
        samples=4,
    )


def test_endpoint_identity_covers_the_matching_keys() -> None:
    ep = _endpoint()
    ident = endpoint_identity(ep)
    assert ident.node_id == "deathstar"
    assert ident.handle == "deathstar/k2/llama.cpp@k2/" + "b" * 64


def test_endpoint_identity_handle_format() -> None:
    ep = _endpoint(artifact="c" * 64)
    assert endpoint_identity(ep).handle.endswith(f"/{ep.model_id}/{ep.runtime_id}/" f"{ep.model_artifact_sha256}")


def test_comparable_key_excludes_model_and_runtime() -> None:
    ep = _endpoint()
    key = endpoint_comparability_key(ep)
    assert key.task_family == "decision_judge"
    assert key.context_bucket == 4096
    assert key.measurement_scope == "runtime_local"
    assert key.measurement_origin_node_id is None


def test_different_nodes_are_comparable_as_alternatives() -> None:
    report = endpoint_observations_comparable(_endpoint(node="deathstar"), _endpoint(node="xwing"))
    assert report.comparable is True
    assert "task_family" in report.comparable_keys
    assert report.observable_a_node_id == "deathstar"
    assert report.observable_b_node_id == "xwing"


def test_different_quantization_is_comparable() -> None:
    report = endpoint_observations_comparable(
        _endpoint(quantization="q4_0"),
        _endpoint(quantization="q8_0"),
    )
    assert report.comparable is True


def test_different_context_bucket_is_not_comparable() -> None:
    report = endpoint_observations_comparable(
        _endpoint(context_bucket=4096),
        _endpoint(context_bucket=8192),
    )
    assert report.comparable is False
    assert "context_bucket" in report.differing_keys


def test_different_task_family_is_not_comparable() -> None:
    report = endpoint_observations_comparable(
        _endpoint(task_family="decision_judge"),
        _endpoint(task_family="repo_work"),
    )
    assert report.comparable is False
    assert "task_family" in report.differing_keys


def test_case_insensitive_task_family_matching() -> None:
    report = endpoint_observations_comparable(
        _endpoint(task_family="decision_judge"),
        _endpoint(task_family="DECISION_JUDGE"),
    )
    assert report.comparable is True


def test_different_scope_is_not_comparable() -> None:
    report = endpoint_observations_comparable(
        _endpoint(scope="runtime_local"),
        _endpoint(scope="end_to_end"),
    )
    assert report.comparable is False
    assert "measurement_scope" in report.differing_keys


def test_same_artifact_hash_is_required_when_both_are_present() -> None:
    report = endpoint_observations_comparable(
        _endpoint(artifact="a" * 64),
        _endpoint(artifact="c" * 64),
    )
    assert report.comparable is False
    assert "model_artifact_sha256" in report.differing_keys


def test_one_side_missing_hash_is_comparable() -> None:
    report = endpoint_observations_comparable(
        _endpoint(artifact=None),
        _endpoint(artifact="b" * 64),
    )
    assert report.comparable is True
    assert "model_artifact_sha256" not in report.comparable_keys
    assert report.artifact_hash == "b" * 64


def test_comparable_key_from_observation() -> None:
    key = endpoint_comparability_key(_endpoint())
    assert isinstance(key, EndpointComparabilityKey)
    assert key.task_family == "decision_judge"


def test_group_observations_by_full_identity() -> None:
    ep1 = _endpoint(runtime="llama.cpp@k2")
    ep2 = _endpoint(runtime="llama.cpp@k2")
    ep3 = _endpoint(runtime="llama.cpp@k2", artifact="c" * 64)
    document = FleetLatencyMapV1(
        schema=SCHEMA,
        captured_at=NOW,
        origin_node_id="x1-370",
        endpoints=[ep1, ep2, ep3],
    )
    groups = group_observations_by_full_identity(document)
    handle = "deathstar/k2/llama.cpp@k2/" + "b" * 64
    assert handle in groups
    assert len(groups[handle]) == 2
    assert len(groups) == 2


def test_check_endpoint_identity_conflicts_detects_hash_mismatch() -> None:
    document = FleetLatencyMapV1(
        schema=SCHEMA,
        captured_at=NOW,
        origin_node_id="x1-370",
        endpoints=[
            _endpoint(artifact="a" * 64),
            _endpoint(artifact="c" * 64),
        ],
    )
    conflicts = check_endpoint_identity_conflicts(document)
    assert len(conflicts) == 1
    assert conflicts[0]["type"] == "artifact_mismatch"
    assert len(conflicts[0]["distinct_hashes"]) == 2


def test_check_endpoint_identity_conflicts_allows_different_hash_on_different_identity() -> None:
    document = FleetLatencyMapV1(
        schema=SCHEMA,
        captured_at=NOW,
        origin_node_id="x1-370",
        endpoints=[
            _endpoint(node="deathstar", runtime="llama.cpp@k2"),
            _endpoint(node="xwing", runtime="llama.cpp@k2"),
        ],
    )
    conflicts = check_endpoint_identity_conflicts(document)
    assert len(conflicts) == 0


def test_check_endpoint_identity_conflicts_allows_different_quantization() -> None:
    document = FleetLatencyMapV1(
        schema=SCHEMA,
        captured_at=NOW,
        origin_node_id="x1-370",
        endpoints=[
            _endpoint(quantization="q4_0"),
            _endpoint(quantization="q8_0"),
        ],
    )
    conflicts = check_endpoint_identity_conflicts(document)
    assert len(conflicts) == 0


def test_check_endpoint_identity_conflicts_allows_different_task_family() -> None:
    document = FleetLatencyMapV1(
        schema=SCHEMA,
        captured_at=NOW,
        origin_node_id="x1-370",
        endpoints=[
            _endpoint(task_family="decision_judge"),
            _endpoint(task_family="repo_work"),
        ],
    )
    conflicts = check_endpoint_identity_conflicts(document)
    assert len(conflicts) == 0
