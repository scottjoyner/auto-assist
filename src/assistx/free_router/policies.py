from __future__ import annotations

from typing import Final

from .schemas import ProviderPolicy, ProviderPolicyRecord

RESERVED_PROVIDER_PREFIXES: Final[set[str]] = {"z-ai", "zai", "zhipu", "glm-cn"}
PAYMENT_REQUIRED_PROVIDER_PREFIXES: Final[set[str]] = {"cerebras"}

ZAI_POLICY: Final[ProviderPolicyRecord] = ProviderPolicyRecord(
    provider_id="z-ai",
    policy=ProviderPolicy.reserve,
    reason="Z.AI models are held in reserve; not admitted to free-capacity routing until "
          "reserve policy is explicitly lifted by operator.",
    models=["glm-4-plus", "glm-4-air", "glm-4-flash", "zai-*"],
)

CEREBRAS_POLICY: Final[ProviderPolicyRecord] = ProviderPolicyRecord(
    provider_id="cerebras",
    policy=ProviderPolicy.payment_required,
    reason="Cerebras requires a payment-required state. Wafer-scale inference is unavailable "
          "under free-capacity admission; do not route unless payment credentials are on file "
          "and approved by auto-assist scheduling authority.",
    models=["llama-3.3-70b", "llama-3.1-8b", "zephyr-*", "cerebras/*"],
)

DEFAULT_POLICIES: Final[list[ProviderPolicyRecord]] = [ZAI_POLICY, CEREBRAS_POLICY]


def classify_provider(provider_id: str) -> ProviderPolicyRecord:
    normalised = provider_id.lower().replace("/", "-").replace("_", "-")
    for prefix in RESERVED_PROVIDER_PREFIXES:
        if normalised.startswith(prefix):
            return ZAI_POLICY
    for prefix in PAYMENT_REQUIRED_PROVIDER_PREFIXES:
        if normalised.startswith(prefix):
            return CEREBRAS_POLICY
    return ProviderPolicyRecord(
        provider_id=provider_id,
        policy=ProviderPolicy.allowed,
        reason="No reserve or payment-required restriction on record.",
        models=[],
    )
