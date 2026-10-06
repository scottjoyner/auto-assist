from datetime import datetime, timedelta

import pytest

from assistx.fleet_latency_evidence import (
    MIN_SAMPLES_FOR_REPORTABLE_LATENCY,
    StreamSampleAggregation,
    aggregate_probe_samples,
    probe_aggregation_to_endpoint_evidence,
)
from assistx.fleet_latency_shadow import EvidenceStatus, classify_endpoint_status


NOW = datetime(2026, 10, 2, 23, 0, tzinfo=datetime.now().astimezone().tzinfo)


def _probe_result(
    *,
    ttft_ms: float = 100.0,
    wall_ms: float = 500.0,
    first_sse_ms: float = 80.0,
    first_reasoning_ms: float | None = None,
    first_content_ms: float = 300.0,
    reasoning_events: int = 0,
    usage: dict[str, int] | None = None,
) -> dict:
    return {
        "base_url": "http://node:1234/v1",
        "model_id": "k2",
        "ttft_ms": ttft_ms,
        "wall_ms": wall_ms,
        "first_sse_event_ms": first_sse_ms,
        "first_reasoning_ms": first_reasoning_ms,
        "first_content_ms": first_content_ms,
        "reasoning_events": reasoning_events,
        "content_events": 1,
        "usage": usage,
        "evidence_only": True,
    }


def test_single_probe_cannot_be_aggregated() -> None:
    with pytest.raises(ValueError, match="at least 4"):
        aggregate_probe_samples([_probe_result()])


def test_below_threshold_cannot_be_aggregated() -> None:
    with pytest.raises(ValueError, match="at least 4"):
        aggregate_probe_samples([_probe_result() for _ in range(3)])


def test_aggregation_requires_min_samples_constant() -> None:
    assert MIN_SAMPLES_FOR_REPORTABLE_LATENCY >= 4
    samples = [_probe_result(ttft_ms=float(i)) for i in range(MIN_SAMPLES_FOR_REPORTABLE_LATENCY)]
    agg = aggregate_probe_samples(samples)
    assert agg.samples == 4
    # Linear interpolation over [0, 1, 2, 3].
    assert agg.ttft_ms_p50 == 1.5
    assert agg.ttft_ms_p95 == 2.85


def test_aggregation_computes_wall_and_timing_percentiles() -> None:
    samples = [_probe_result(wall_ms=float(i * 100), first_sse_ms=float(i * 80)) for i in range(4)]
    agg = aggregate_probe_samples(samples)
    assert agg.wall_ms_p50 == 150.0
    assert agg.first_sse_event_ms_p50 == 120.0


def test_reasoning_events_set_ttft_basis() -> None:
    samples = [_probe_result(reasoning_events=1, first_reasoning_ms=110.0)]
    samples += [_probe_result(reasoning_events=0, first_reasoning_ms=None)] * 3
    agg = aggregate_probe_samples(samples)
    assert agg.ttft_basis == "reasoning_or_content"
    assert agg.first_reasoning_ms_p50 == 110.0


def test_content_only_model_keeps_basis() -> None:
    samples = [_probe_result(reasoning_events=0, first_reasoning_ms=None) for _ in range(4)]
    agg = aggregate_probe_samples(samples)
    assert agg.ttft_basis == "content_only"
    assert agg.first_reasoning_ms_p50 is None


def test_aggregation_summarizes_usage_tokens() -> None:
    samples = [
        _probe_result(usage={"prompt_tokens": 10, "completion_tokens": 5}),
        _probe_result(usage={"prompt_tokens": 20, "completion_tokens": 10}),
    ]
    samples += [_probe_result() for _ in range(2)]
    agg = aggregate_probe_samples(samples)
    assert agg.usage == {"prompt_tokens": 30, "completion_tokens": 15}


def test_endpoint_evidence_is_not_reportable_below_threshold() -> None:
    agg = StreamSampleAggregation(
        base_url="http://node:1234/v1",
        model_id="k2",
        ttft_basis="content_only",
        samples=3,
        ttft_ms_p50=90.0,
        ttft_ms_p95=90.0,
        wall_ms_p50=500.0,
        wall_ms_p95=500.0,
        first_sse_event_ms_p50=80.0,
        first_sse_event_ms_p95=80.0,
        first_content_ms_p50=300.0,
        first_content_ms_p95=300.0,
        observed_at=NOW,
    )
    ep = probe_aggregation_to_endpoint_evidence(
        agg,
        node_id="deathstar",
        runtime_id="llama.cpp@abc",
        task_family="decision_judge",
        observed_at=NOW,
    )
    assert (
        classify_endpoint_status(ep, now=NOW, stale_after_seconds=300)
        == EvidenceStatus.LOW_SAMPLE
    )


def test_probe_aggregation_to_endpoint_evidence_populates_fields() -> None:
    samples = [_probe_result(ttft_ms=float(i)) for i in range(4)]
    agg = aggregate_probe_samples(samples)
    ep = probe_aggregation_to_endpoint_evidence(
        agg,
        node_id="deathstar",
        runtime_id="llama.cpp@abc",
        task_family="decision_judge",
        model_artifact_sha256="a" * 64,
        quantization="q4_0",
        context_bucket=4096,
        measurement_scope="runtime_local",
    )
    assert ep.node_id == "deathstar"
    assert ep.model_artifact_sha256 == "a" * 64
    assert ep.quantization == "q4_0"
    assert ep.context_bucket == 4096
    assert ep.measurement_scope == "runtime_local"
    assert ep.samples == 4
    assert ep.ttft_basis == "content_only"


def test_probe_aggregation_supports_end_to_end_scope() -> None:
    agg = aggregate_probe_samples([_probe_result() for _ in range(4)])
    ep = probe_aggregation_to_endpoint_evidence(
        agg,
        node_id="deathstar",
        runtime_id="llama.cpp@abc",
        task_family="decision_judge",
        measurement_scope="end_to_end",
        measurement_origin_node_id="x1-370",
    )
    assert ep.measurement_scope == "end_to_end"
    assert ep.measurement_origin_node_id == "x1-370"
