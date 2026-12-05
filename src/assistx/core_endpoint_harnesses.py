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
    "local/qwen4-35b-a3b": EndpointHarness(
        "x1-370", "lmstudio-x1-370", "qwen/qwen4-35b-a3b",
        "qwen", 32768, 8192, 1024, 4, 900, "x1-370-shared"),
    "local/ornith-1.5-35b": EndpointHarness(
        "xwing", "lmstudio-xwing", "ornith-1.5-35b-a3b-apex-mtp",
        "ornith", 32768, 8192, 1536, 4, 600, "xwing"),
    "local/deathstar-lfm3-omni-2b-q8": EndpointHarness(
        "deathstar", "llama-cpp-deathstar-omni-q8",
        "deathstar-lfm3-omni-2b-q8-rx480", "lfm3", 8192, 3072, 512,
        2, 90, "deathstar"),
    "local/macbook-air-lfm3-omni-2b": EndpointHarness(
        "scotts-macbook-air", "lmstudio-scotts-macbook-air",
        "lfm3-omni-2b", "omni_text", 4096, 2048, 384,
        2, 90, "scotts-macbook-air"),
})

def match_core_harness(alias, provider_model, profile):
    """Reject alias/model/profile substitution before any effect."""
    entry = CORE_HARNESSES.get(alias)
    if entry is None:
        if any(h.provider_model == provider_model for h in CORE_HARNESSES.values()):
            raise ValueError("core model requires exact core alias")
        return None
    if entry.provider_model != provider_model or entry.profile != profile:
        raise ValueError("core endpoint binding mismatch")
    return entry
