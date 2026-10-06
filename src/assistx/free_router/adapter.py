from __future__ import annotations

import logging
import time
from typing import Any, Callable
from urllib.parse import urlparse, urljoin

import requests

from .policies import classify_provider, DEFAULT_POLICIES
from .schemas import (
    EndpointDiscovery,
    EndpointKind,
    ProbeStatus,
    ProviderPolicy,
    ProviderPolicyRecord,
    QualifiedFreeModel,
    RouterAliasEntry,
    ToolCapability,
)

logger = logging.getLogger(__name__)

REQUEST_TIMEOUT_SECONDS = 15
KILO_MODELS_PATH = "/models"
OPENAI_MODELS_PATH = "/v1/models"
OPENAI_CHAT_PATH = "/v1/chat/completions"


class AdapterError(Exception):
    """Fail-closed: unknown pricing or identity."""


def _detect_endpoint_kind(base_url: str, response_data: dict) -> EndpointKind:
    if "data" in response_data and isinstance(response_data["data"], list):
        first = response_data["data"][0] if response_data["data"] else {}
        if "pricing" in first and "autoRouting" in first:
            return EndpointKind.kilo
        if "id" in first and "capabilities" in first:
            return EndpointKind.omni_route
        if "id" in first and "pricing" in first:
            return EndpointKind.open_router_compat
    raise AdapterError(
        f"Cannot classify endpoint response shape. Keys at root: {list(response_data.keys())}"
    )


def _parse_kilo_model(raw: dict, provider: str) -> QualifiedFreeModel | None:
    pricing_raw = raw.get("pricing", {})
    prompt = str(pricing_raw.get("prompt", "unknown"))
    completion = str(pricing_raw.get("completion", "unknown"))
    is_free = bool(raw.get("isFree", False))
    if not is_free and not (prompt == "0" and completion == "0"):
        return None
    supported = raw.get("supported_parameters", [])
    capabilities = ToolCapability(
        tool_calling="tools" in supported,
        reasoning="reasoning" in supported or "include_reasoning" in supported,
        vision="image" in raw.get("architecture", {}).get("input_modalities", []),
        structured_output=bool(raw.get("opencode", {}).get("structured_output")),
    )
    model_id = raw.get("id", "")
    return QualifiedFreeModel(
        model_id=model_id,
        provider=provider,
        display_name=raw.get("name", model_id),
        pricing=_kilo_pricing(pricing_raw),
        capabilities=capabilities,
        context_length=raw.get("context_length"),
        raw=raw,
    )


def _kilo_pricing(pricing_raw: dict) -> Any:
    from .schemas import ModelPricing
    return ModelPricing(
        prompt=str(pricing_raw.get("prompt", "unknown")),
        completion=str(pricing_raw.get("completion", "unknown")),
        request=str(pricing_raw.get("request", "0")),
        is_free=True,
    )


def _parse_openai_compat_model(raw: dict, provider: str) -> QualifiedFreeModel | None:
    pricing_raw = raw.get("pricing", {})
    prompt = str(pricing_raw.get("prompt", pricing_raw.get("input", "unknown")))
    completion = str(pricing_raw.get("completion", pricing_raw.get("output", "unknown")))
    model_id = raw.get("id", "")
    is_free = bool(raw.get("isFree", False)) or (
        prompt in ("0", "0.0") and completion in ("0", "0.0")
    )
    if not is_free:
        return None
    caps_raw = raw.get("capabilities", {})
    capabilities = ToolCapability(
        tool_calling=bool(caps_raw.get("tool_calling", caps_raw.get("supportsTools", False))),
        reasoning=bool(caps_raw.get("reasoning", caps_raw.get("supportsReasoning", False))),
        vision=bool(caps_raw.get("vision", False)),
        structured_output=bool(caps_raw.get("structured_output", False)),
    )
    return QualifiedFreeModel(
        model_id=model_id,
        provider=provider,
        display_name=raw.get("name", raw.get("id", "")),
        pricing=_openai_pricing(pricing_raw),
        capabilities=capabilities,
        context_length=raw.get("context_length"),
        raw=raw,
    )


def _openai_pricing(pricing_raw: dict) -> Any:
    from .schemas import ModelPricing
    prompt = pricing_raw.get("prompt", pricing_raw.get("input", "unknown"))
    completion = pricing_raw.get("completion", pricing_raw.get("output", "unknown"))
    return ModelPricing(
        prompt=str(prompt),
        completion=str(completion),
        is_free=True,
    )


def _extract_router_aliases(
    raw_models: list[dict],
    endpoint_kind: EndpointKind,
) -> list[RouterAliasEntry]:
    aliases: list[RouterAliasEntry] = []
    for raw in raw_models:
        model_id = raw.get("id", "")
        if not model_id:
            continue
        auto_routing = raw.get("autoRouting")
        if auto_routing and isinstance(auto_routing, dict):
            targets = auto_routing.get("models", [])
            if targets:
                aliases.append(
                    RouterAliasEntry(
                        alias=model_id,
                        resolved_model_id=targets[0] if targets else model_id,
                        is_router=True,
                        auto_routing_targets=targets,
                    )
                )
                continue
        if "/" in model_id:
            provider, _, mid = model_id.partition("/")
            aliases.append(
                RouterAliasEntry(
                    alias=model_id,
                    resolved_model_id=mid,
                    is_router=False,
                )
            )
    return aliases


def _build_provider_policies(
    qualified: list[QualifiedFreeModel],
) -> tuple[list[ProviderPolicyRecord], list[QualifiedFreeModel]]:
    seen_providers: dict[str, ProviderPolicyRecord] = {}
    allowed: list[QualifiedFreeModel] = []
    for model in qualified:
        record = classify_provider(model.provider)
        if record.policy == ProviderPolicy.reserve:
            continue
        if record.policy == ProviderPolicy.payment_required:
            continue
        seen_providers[model.provider] = record
        allowed.append(model)
    policy_list = list(seen_providers.values()) + [
        p for p in DEFAULT_POLICIES if p.provider_id not in seen_providers
    ]
    return policy_list, allowed


def _normalise_base_url(raw_url: str) -> str:
    parsed = urlparse(raw_url)
    return f"{parsed.scheme}://{parsed.netloc}"


def probe_endpoint(
    base_url: str,
    bearer_token: str = "anonymous",
    http_get: Callable[..., requests.Response] | None = None,
) -> tuple[
    EndpointDiscovery,
    list[QualifiedFreeModel],
    list[RouterAliasEntry],
    list[ProviderPolicyRecord],
    int,
]:
    """
    Probe an OmniRoute/9router-compatible endpoint and return discovery metadata,
    qualified free models, and router alias mappings.

    Raises AdapterError on unknown response shapes or pricing/identity failure (fail-closed).
    """
    if http_get is None:
        http_get = requests.get
    normalised_base = _normalise_base_url(base_url)
    models_path = urljoin(normalised_base + "/", KILO_MODELS_PATH.lstrip("/"))
    chat_path = urljoin(normalised_base + "/", OPENAI_CHAT_PATH.lstrip("/"))

    headers = {"Authorization": f"Bearer {bearer_token}"}
    latency_ms: float | None = None
    probe_status = ProbeStatus.unknown
    error_msg: str | None = None
    raw_data: dict = {}
    endpoint_kind = EndpointKind.omni_route

    for path in (models_path,):
        try:
            t0 = time.monotonic()
            resp = http_get(path, headers=headers, timeout=REQUEST_TIMEOUT_SECONDS)
            latency_ms = (time.monotonic() - t0) * 1000.0
            resp.raise_for_status()
            raw_data = resp.json()
            endpoint_kind = _detect_endpoint_kind(normalised_base, raw_data)
            probe_status = ProbeStatus.reachable
            break
        except requests.exceptions.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else 0
            if status == 401:
                probe_status = ProbeStatus.auth_failed
                error_msg = f"Auth failed at {path}: {exc}"
                break
            if status == 404 and path == models_path:
                continue
            error_msg = f"HTTP {status} at {path}: {exc}"
            probe_status = ProbeStatus.unreachable
        except requests.exceptions.ConnectionError as exc:
            error_msg = f"Connection refused at {path}: {exc}"
            probe_status = ProbeStatus.unreachable
        except requests.exceptions.Timeout:
            error_msg = f"Timeout after {REQUEST_TIMEOUT_SECONDS}s at {path}"
            probe_status = ProbeStatus.unreachable
        except Exception as exc:
            error_msg = f"Unexpected error probing {path}: {exc}"
            probe_status = ProbeStatus.unknown

    if probe_status != ProbeStatus.reachable:
        discovery = EndpointDiscovery(
            endpoint_url=normalised_base,
            kind=endpoint_kind,
            probe_status=probe_status,
            latency_ms=latency_ms,
            error=error_msg,
        )
        return discovery, [], [], [], 0

    raw_list = raw_data.get("data", [])
    if not isinstance(raw_list, list):
        raise AdapterError(
            f"Expected 'data' list in endpoint response; got {type(raw_list).__name__}"
        )

    qualified: list[QualifiedFreeModel] = []
    parser = _parse_kilo_model if endpoint_kind == EndpointKind.kilo else _parse_openai_compat_model
    kilo_provider_prefix = "kilo" if endpoint_kind == EndpointKind.kilo else "openai"

    for raw in raw_list:
        model_id = raw.get("id", "")
        if not model_id:
            continue
        if "/" in model_id:
            model_provider = model_id.split("/")[0]
        else:
            model_provider = kilo_provider_prefix
        try:
            result = parser(raw, model_provider)
            if result is not None:
                qualified.append(result)
        except (AdapterError, ValueError) as exc:
            logger.debug("Skipping model %s: %s", model_id, exc)

    aliases = _extract_router_aliases(raw_list, endpoint_kind)
    provider_policies, admitted = _build_provider_policies(qualified)
    excluded_count = len(qualified) - len(admitted)

    discovery = EndpointDiscovery(
        endpoint_url=normalised_base,
        kind=endpoint_kind,
        probe_status=ProbeStatus.reachable,
        latency_ms=latency_ms,
        total_models_reported=len(raw_list),
        free_models_qualified=len(admitted),
    )

    return discovery, admitted, aliases, provider_policies, excluded_count
