"""Statistical semantics of measured shadow evidence.

A single-shot stream probe is one observation.  Latency evidence is reportable
only once an independent sample set reaches MIN_SAMPLES_FOR_REPORTABLE_LATENCY
(4) observations; below that threshold it must be treated as insufficient.
"""
from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from .fleet_latency_shadow import (
    EndpointLatencyObservation,
    MIN_SAMPLES_FOR_REPORTABLE_LATENCY,
)


def _percentile(values: list[float], percentile: float) -> float:
    if not values:
        raise ValueError("cannot calculate percentile of empty sample")
    if not 0 <= percentile <= 1:
        raise ValueError("percentile must be between 0 and 1")
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = percentile * (len(ordered) - 1)
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    weight = position - lower
    return ordered[lower] + (ordered[upper] - ordered[lower]) * weight


class StreamSampleAggregation(BaseModel):
    """Aggregate of multiple single-shot probe results into reportable evidence.

    Fields are named to round-trip cleanly into EndpointLatencyObservation so
    the aggregated result can be appended to a latency map.
    """

    base_url: str
    model_id: str
    ttft_basis: str = Field(
        description=(
            "How ttft_ms was derived: the first generated semantic token is "
            "reasoning_content OR ordinary content, whichever arrives first."
        ),
    )
    samples: int = Field(ge=1)
    ttft_ms_p50: float = Field(ge=0)
    ttft_ms_p95: float = Field(ge=0)
    wall_ms_p50: float = Field(ge=0)
    wall_ms_p95: float = Field(ge=0)
    first_sse_event_ms_p50: float | None = Field(default=None, ge=0)
    first_sse_event_ms_p95: float | None = Field(default=None, ge=0)
    first_reasoning_ms_p50: float | None = Field(default=None, ge=0)
    first_reasoning_ms_p95: float | None = Field(default=None, ge=0)
    first_content_ms_p50: float | None = Field(default=None, ge=0)
    first_content_ms_p95: float | None = Field(default=None, ge=0)
    usage: dict[str, int] | None = None
    observed_at: datetime | None = None

    def model_post_init(self, __context) -> None:
        if self.ttft_ms_p95 < self.ttft_ms_p50:
            raise ValueError("ttft_ms_p95 must be >= ttft_ms_p50")
        if self.wall_ms_p95 < self.wall_ms_p50:
            raise ValueError("wall_ms_p95 must be >= wall_ms_p50")
        for label in ("first_sse_event", "first_reasoning", "first_content"):
            p50 = getattr(self, f"{label}_ms_p50")
            p95 = getattr(self, f"{label}_ms_p95")
            if (p50 is None) != (p95 is None):
                raise ValueError(f"{label} p50/p95 must be supplied together")
            if p50 is not None and p95 is not None and p95 < p50:
                raise ValueError(f"{label}_ms_p95 must be >= {label}_ms_p50")


def aggregate_probe_samples(
    probe_results: list[dict[str, Any]] | None,
) -> StreamSampleAggregation:
    """Aggregate independent single-shot stream probes into reportable evidence.

    Requires at least MIN_SAMPLES_FOR_REPORTABLE_LATENCY results; a single probe
    can never be elevated to reportable evidence here, so a supervisor can never
    be presented with a one-shot measurement as established fact.
    """
    if not probe_results:
        raise ValueError("aggregation requires at least one probe result")
    if len(probe_results) < MIN_SAMPLES_FOR_REPORTABLE_LATENCY:
        raise ValueError(
            f"aggregation requires at least {MIN_SAMPLES_FOR_REPORTABLE_LATENCY} probe "
            f"results, got {len(probe_results)}"
        )

    ttfts = [r["ttft_ms"] for r in probe_results if r.get("ttft_ms") is not None]
    walls = [r["wall_ms"] for r in probe_results if r.get("wall_ms") is not None]
    sse = [r["first_sse_event_ms"] for r in probe_results if r.get("first_sse_event_ms") is not None]
    reasoning = [r["first_reasoning_ms"] for r in probe_results if r.get("first_reasoning_ms") is not None]
    content = [r["first_content_ms"] for r in probe_results if r.get("first_content_ms") is not None]

    usage_prompt = 0
    usage_completion = 0
    usage = None
    for r in probe_results:
        u = r.get("usage")
        if isinstance(u, dict):
            usage_prompt += int(u.get("prompt_tokens") or 0)
            usage_completion += int(u.get("completion_tokens") or 0)
            usage = u
    aggregated_usage: dict[str, int] | None = None
    if usage_prompt > 0 or usage_completion > 0:
        aggregated_usage = {"prompt_tokens": usage_prompt, "completion_tokens": usage_completion}

    ttft_basis = "content_only"
    for r in probe_results:
        if r.get("reasoning_events", 0) > 0:
            ttft_basis = "reasoning_or_content"
            break

    return StreamSampleAggregation(
        base_url=probe_results[0].get("base_url", ""),
        model_id=probe_results[0].get("model_id", ""),
        ttft_basis=ttft_basis,
        samples=len(probe_results),
        ttft_ms_p50=round(_percentile(ttfts, 0.5), 3),
        ttft_ms_p95=round(_percentile(ttfts, 0.95), 3),
        wall_ms_p50=round(_percentile(walls, 0.5), 3),
        wall_ms_p95=round(_percentile(walls, 0.95), 3),
        first_sse_event_ms_p50=(
            round(_percentile(sse, 0.5), 3) if sse else None
        ),
        first_sse_event_ms_p95=(
            round(_percentile(sse, 0.95), 3) if sse else None
        ),
        first_reasoning_ms_p50=(
            round(_percentile(reasoning, 0.5), 3) if reasoning else None
        ),
        first_reasoning_ms_p95=(
            round(_percentile(reasoning, 0.95), 3) if reasoning else None
        ),
        first_content_ms_p50=(
            round(_percentile(content, 0.5), 3) if content else None
        ),
        first_content_ms_p95=(
            round(_percentile(content, 0.95), 3) if content else None
        ),
        usage=aggregated_usage,
        observed_at=(probe_results[-1].get("captured_at") or datetime.now(UTC)),
    )


def probe_aggregation_to_endpoint_evidence(
    agg: StreamSampleAggregation,
    *,
    node_id: str,
    runtime_id: str,
    task_family: str,
    model_artifact_sha256: str | None = None,
    quantization: str | None = None,
    context_bucket: int = 4096,
    measurement_scope: Literal["runtime_local", "end_to_end"] = "runtime_local",
    measurement_origin_node_id: str | None = None,
    prompt_tok_s: float = 400.0,
    decode_tok_s: float = 40.0,
    timeout_rate: float = 0.0,
    runtime_success_rate: float = 1.0,
    cold_start_ms_p50: float = 0.0,
    observed_at: datetime | None = None,
    warm_state: Literal["warm", "cold", "unknown"] = "unknown",
) -> EndpointLatencyObservation:
    """Convert a reportable probe aggregation into an endpoint observation.

    The aggregation carries p50/p95 for the semantic TTFT, the first SSE event,
    first reasoning, and first content, plus the wall time; the builder
    normalizes them into the endpoint evidence schema.
    """
    return EndpointLatencyObservation(
        node_id=node_id,
        model_id=agg.model_id,
        runtime_id=runtime_id,
        task_family=task_family,
        model_artifact_sha256=model_artifact_sha256,
        quantization=quantization,
        context_bucket=context_bucket,
        concurrency=1,
        warm_state=warm_state,
        measurement_scope=measurement_scope,
        measurement_origin_node_id=measurement_origin_node_id,
        ttft_basis=agg.ttft_basis,
        ttft_ms_p50=agg.ttft_ms_p50,
        ttft_ms_p95=agg.ttft_ms_p95,
        first_sse_event_ms_p50=agg.first_sse_event_ms_p50,
        first_sse_event_ms_p95=agg.first_sse_event_ms_p95,
        first_reasoning_ms_p50=agg.first_reasoning_ms_p50,
        first_reasoning_ms_p95=agg.first_reasoning_ms_p95,
        first_content_ms_p50=agg.first_content_ms_p50,
        first_content_ms_p95=agg.first_content_ms_p95,
        prompt_tok_s=prompt_tok_s,
        decode_tok_s=decode_tok_s,
        wall_ms_p50=agg.wall_ms_p50,
        wall_ms_p95=agg.wall_ms_p95,
        timeout_rate=timeout_rate,
        runtime_success_rate=runtime_success_rate,
        cold_start_ms_p50=cold_start_ms_p50,
        observed_at=observed_at or datetime.now(UTC),
        samples=agg.samples,
    )
