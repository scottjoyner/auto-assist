"""Pinned core fleet identities and conservative harness ceilings.
These are scheduling policy ceilings, not capacity attestations or grants.
The claim broker must independently bind the current physical runtime and slot.
"""
from dataclasses import dataclass
from types import MappingProxyType

@dataclass(frozen=True)
class EndpointHarness:
    node_id: str
    provider: str
    provider_model: str
    profile: str
    context_ceiling: int
    input_ceiling: int
    output_ceiling: int
    rounds: int
    wall_seconds: int
    resource_group: str

CORE_HARNESSES = MappingProxyType({
    "local/inkling-2-mini": EndpointHarness(
        "x1-370", "lmstudio-x1-370", "thinkingmachines/inkling-2-mini",
        "inkling", 32768, 8192, 1536, 4, 180, "x1-370-shared"),
    "local/qwen4-35b-a3b-strata": EndpointHarness(
        "x1-370", "strata-x1-370-r9700", "qwen4-35b-a3b-balanced",
        "qwen", 262144, 8192, 1024, 4, 900, "x1-370-shared"),
    # Compact and Balanced are distinct provider models. Benchmark capacity
    # is not an admission grant; retain the conservative Qwen harness budget.
    "local/qwen4-35b-a3b-strata-compact": EndpointHarness(
        "x1-370", "strata-x1-370-r9700", "qwen4-35b-a3b-compact",
        "qwen", 262144, 8192, 1024, 4, 900, "x1-370-shared"),
    "local/qwen4-35b-a3b": EndpointHarness(
        "x1-370", "lmstudio-x1-370", "qwen/qwen4-35b-a3b",
        "qwen", 32768, 8192, 1024, 4, 900, "x1-370-shared"),
    # X-Wing's wrapper advertises a distinct provider ID. Keep its host
    # resource fence independent of the R9700, shared with X-Wing Inkling.
    "local/xwing-qwen4-35b-a3b-strata-compact": EndpointHarness(
        "xwing", "strata-xwing", "strata/qwen4-35b-a3b-compact",
        "qwen", 65536, 8192, 1024, 4, 900, "xwing"),
    "local/xwing-inkling-2-mini": EndpointHarness(
        "xwing", "lmstudio-xwing", "thinkingmachines/inkling-2-mini",
        "inkling", 32768, 8192, 1536, 4, 600, "xwing"),
    "local/deathstar-lfm3-omni-2b-q8": EndpointHarness(
        "deathstar", "llama-cpp-deathstar-omni-q8",
        "deathstar-lfm3-omni-2b-q8-rx480", "lfm3", 8192, 3072, 512,
        2, 90, "deathstar"),
    "local/macbook-air-lfm3-omni-2b": EndpointHarness(
        "scotts-macbook-air", "lmstudio-scotts-macbook-air",
        "lfm3-omni-2b", "omni_text", 4096, 2048, 384,
        2, 90, "scotts-macbook-air"),
})

RETIRED_CORE_ALIASES = frozenset({"local/ornith-1.5-35b"})

def match_core_harness(alias, provider_model, profile):
    """Reject alias/model/profile substitution before any effect."""
    if alias in RETIRED_CORE_ALIASES:
        raise ValueError("retired core alias requires fresh admission")
    entry = CORE_HARNESSES.get(alias)
    if entry is None:
        if any(h.provider_model == provider_model for h in CORE_HARNESSES.values()):
            raise ValueError("core model requires exact core alias")
        return None
    if entry.provider_model != provider_model or entry.profile != profile:
        raise ValueError("core endpoint binding mismatch")
    return entry


@dataclass(frozen=True)
class ProjectedEndpoint:
    alias: str
    policy: EndpointHarness
    runtime_id: str
    model_instance_id: str
    artifact_fingerprint: str
    context_window: int


def resolve_projected_endpoint(projection, alias):
    """Resolve one unambiguous model from the currently approved inventory.

    Provider names in the signed projection are generated from node/runtime
    identities and need not equal the static router configuration names.
    The caller still must validate fresh claim, supply, and physical slot.
    """
    import time
    policy = CORE_HARNESSES.get(alias)
    if policy is None:
        raise ValueError("unknown core endpoint alias")
    expiry = getattr(projection, "expires_at_ms", None)
    generation = getattr(projection, "generation", None)
    if (type(expiry) is not int or expiry <= int(time.time()*1000)
            or type(generation) is not int or generation <= 0):
        raise ValueError("stale core projection")
    found = []
    for provider in getattr(projection, "providers", ()):
        if not isinstance(provider, dict) or provider.get("enabled", True) is not True:
            continue
        for model in provider.get("models", ()):
            if not isinstance(model, dict) or model.get("alias") != alias:
                continue
            runtime = provider.get("runtime_instance_id")
            instance = model.get("model_instance_id")
            artifact = model.get("artifact_fingerprint")
            context = model.get("context_window")
            slots = provider.get("parallel_slots")
            if (provider.get("node_id") != policy.node_id
                    or model.get("provider_model") != policy.provider_model
                    or type(slots) is not int or slots <= 0
                    or not all(isinstance(v,str) and v.strip() and len(v)<=256
                               for v in (runtime,instance,artifact))
                    or type(context) is not int or context <= 1
                    or not isinstance(model.get("capabilities"), list)
                    or "local_only" not in model["capabilities"]):
                raise ValueError("projected core identity or capacity mismatch")
            found.append(ProjectedEndpoint(alias,policy,runtime,instance,artifact,
                                           min(context,policy.context_ceiling)))
    if not found or any(x != found[0] for x in found[1:]):
        raise ValueError("core endpoint missing or ambiguous in projection")
    return found[0]


_FAMILY_ORDER = MappingProxyType({
    "engineering": ("local/inkling-2-mini","local/xwing-inkling-2-mini"),
    "reasoning": ("local/qwen4-35b-a3b","local/xwing-inkling-2-mini","local/inkling-2-mini","local/qwen4-35b-a3b-strata","local/qwen4-35b-a3b-strata-compact","local/xwing-qwen4-35b-a3b-strata-compact"),
    "specialist": ("local/xwing-inkling-2-mini","local/inkling-2-mini"),
    "classification": ("local/macbook-air-lfm3-omni-2b","local/deathstar-lfm3-omni-2b-q8"),
    "interactive": ("local/deathstar-lfm3-omni-2b-q8","local/macbook-air-lfm3-omni-2b"),
})


def plan_core_endpoint(projection, *, task_family, allowed_aliases, requested_alias=None,
                       busy_groups=(), dispatch_counts=None):
    """Select an authorized projected candidate; never reserve a slot.

    Busy-group and count inputs are scheduling hints only; the independent
    broker must enforce resource capacity and ambiguity fences at effect time.
    An explicit model request is never substituted.
    """
    if task_family not in _FAMILY_ORDER:
        raise ValueError("unknown core task family")
    allowed = set(allowed_aliases)
    order = _FAMILY_ORDER[task_family]
    if requested_alias is not None:
        if requested_alias not in order:
            raise ValueError("requested core endpoint incompatible with task family")
        order = (requested_alias,)
    candidates = []
    for rank,alias in enumerate(order):
        if alias not in allowed or CORE_HARNESSES[alias].resource_group in busy_groups:
            continue
        try:
            resolved = resolve_projected_endpoint(projection,alias)
        except ValueError:
            continue
        count = (dispatch_counts or {}).get(alias,0)
        if type(count) is not int or count < 0:
            raise ValueError("invalid dispatch count")
        candidates.append((count,rank,resolved))
    return min(candidates,key=lambda row:row[:2])[2] if candidates else None
