from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Callable

import requests

from .adapter import probe_endpoint
from .schemas import (
    FreeCapacityProjection,
    QualifiedFreeModel,
    RouterAliasEntry,
)

logger = logging.getLogger(__name__)


def emit_projection(
    endpoint_url: str,
    bearer_token: str = "anonymous",
    http_get: Callable[..., requests.Response] | None = None,
) -> FreeCapacityProjection:
    """
    Probe the endpoint, apply policies, and emit a machine-readable free-capacity projection.

    This function NEVER mutates routing state, scheduling, or admission decisions.
    It only observes and reports.
    """
    if http_get is None:
        http_get = requests.get

    discovery, admitted, aliases, provider_policies, excluded_count = probe_endpoint(
        base_url=endpoint_url,
        bearer_token=bearer_token,
        http_get=http_get,
    )

    timestamp = datetime.now(timezone.utc).isoformat()
    denial_reasons: dict[str, list[str]] = {}
    denied_models: list[dict[str, str]] = []

    for policy in provider_policies:
        if policy.policy.value != "allowed":
            denial_reasons[policy.provider_id] = [policy.reason]
            for model_id in policy.models:
                denied_models.append({"model_id": model_id, "provider": policy.provider_id})

    all_qualified: list[QualifiedFreeModel] = list(admitted)

    projection = FreeCapacityProjection(
        schema_version="free-router-projection/v1",
        probe_timestamp_utc=timestamp,
        endpoint=discovery,
        qualified_free_models=all_qualified,
        router_aliases=aliases,
        provider_policies=provider_policies,
        excluded_models=denied_models,
        denial_reasons=denial_reasons,
    )
    logger.info(
        "free_router_projection_emitted endpoint=%s kind=%s status=%s "
        "qualified=%d aliases=%d excluded=%d",
        discovery.endpoint_url,
        discovery.kind.value,
        discovery.probe_status.value,
        len(all_qualified),
        len(aliases),
        excluded_count,
    )
    return projection
