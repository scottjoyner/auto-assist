"""
assistx.free_router — Non-authoritative free-capacity adapter for OmniRoute/9router.

This module discovers OmniRoute/9router-compatible OpenAI endpoints, qualifies
exact free models, ingests live pricing/tool metadata, detects router aliases,
and emits machine-readable free-capacity projections.

It NEVER takes scheduling, admission, approval, or mutation authority.
It NEVER auto-routes to paid or reserve providers.
It FAILS CLOSED on unknown pricing or identity.

Reserve policy: Z.AI models are held in reserve.
Payment-required state: Cerebras models require explicit payment approval.
"""
from __future__ import annotations

from .adapter import AdapterError, probe_endpoint
from .policies import DEFAULT_POLICIES, classify_provider
from .projection import emit_projection
from .schemas import (
    EndpointDiscovery,
    EndpointKind,
    FreeCapacityProjection,
    ProbeStatus,
    ProviderPolicy,
    ProviderPolicyRecord,
    QualifiedFreeModel,
    RouterAliasEntry,
    ToolCapability,
)

__all__ = [
    "AdapterError",
    "DEFAULT_POLICIES",
    "EndpointDiscovery",
    "EndpointKind",
    "FreeCapacityProjection",
    "ProbeStatus",
    "ProviderPolicy",
    "ProviderPolicyRecord",
    "QualifiedFreeModel",
    "RouterAliasEntry",
    "ToolCapability",
    "classify_provider",
    "emit_projection",
    "probe_endpoint",
]
