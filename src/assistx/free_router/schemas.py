from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class EndpointKind(str, Enum):
    omni_route = "omni_route"      # /v1/* OpenAI-compatible
    kilo = "kilo"                  # Kilo anonymous /models + /v1/chat/completions
    open_router_compat = "open_router_compat"  # OpenRouter-style /v1/models


class ProbeStatus(str, Enum):
    reachable = "reachable"
    unreachable = "unreachable"
    auth_failed = "auth_failed"
    unknown = "unknown"


class ToolCapability(BaseModel):
    tool_calling: bool = False
    reasoning: bool = False
    vision: bool = False
    structured_output: bool = False


class ModelPricing(BaseModel):
    prompt: str = "unknown"
    completion: str = "unknown"
    request: str = "unknown"
    is_free: bool = False
    currency: str = "USD"


class ProviderPolicy(str, Enum):
    allowed = "allowed"
    reserve = "reserve"
    payment_required = "payment_required"
    excluded = "excluded"


class ProviderPolicyRecord(BaseModel):
    provider_id: str
    policy: ProviderPolicy
    reason: str
    models: list[str] = Field(default_factory=list)


class RouterAliasEntry(BaseModel):
    alias: str
    resolved_model_id: str
    is_router: bool = False
    auto_routing_targets: list[str] = Field(default_factory=list)


class QualifiedFreeModel(BaseModel):
    model_id: str
    provider: str
    display_name: str = ""
    pricing: ModelPricing | None = None
    capabilities: ToolCapability = Field(default_factory=ToolCapability)
    context_length: int | None = None
    is_router_alias: bool = False
    alias_resolves_to: str | None = None
    raw: dict[str, Any] = Field(default_factory=dict)


class EndpointDiscovery(BaseModel):
    endpoint_url: str
    kind: EndpointKind
    probe_status: ProbeStatus
    latency_ms: float | None = None
    error: str | None = None
    total_models_reported: int = 0
    free_models_qualified: int = 0


class FreeCapacityProjection(BaseModel):
    model_config = {"extra": "forbid"}
    schema_version: str = "free-router-projection/v1"
    probe_timestamp_utc: str
    endpoint: EndpointDiscovery
    qualified_free_models: list[QualifiedFreeModel] = Field(default_factory=list)
    router_aliases: list[RouterAliasEntry] = Field(default_factory=list)
    provider_policies: list[ProviderPolicyRecord] = Field(default_factory=list)
    excluded_models: list[dict[str, str]] = Field(default_factory=list)
    denial_reasons: dict[str, list[str]] = Field(default_factory=dict)
