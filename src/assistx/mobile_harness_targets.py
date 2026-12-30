"""Resolve a phone's opaque selection to one approved core harness.

Selection is NOT execution admission. The caller must independently check owner,
claim, current supply and broker capacity before each effect. No network,
credential issuance, fallback or dispatch occurs here.
"""
from dataclasses import dataclass
import hashlib
import hmac
import json
import re
from types import SimpleNamespace
import time

from .core_endpoint_harnesses import CORE_HARNESSES, ProjectedEndpoint, resolve_projected_endpoint

_TARGET = re.compile(r"target:v1:[0-9a-f]{32}")
_MODEL = re.compile(r"model:v1:[0-9a-f]{32}")


@dataclass(frozen=True)
class MobileHarnessTarget:
    target_handle: str
    model_handle: str
    endpoint: ProjectedEndpoint
    generation: int


def _opaque(secret, domain, value):
    return hmac.new(secret.encode("utf-8"), (domain + "\0" + value).encode("utf-8"),
                    hashlib.sha256).hexdigest()[:32]


def candidates(projection, *, handle_secret):
    """Use only a freshly verified server-side projection, never client JSON.

    Return internal targets, not a readiness assertion. Duplicate projected
    physical records or conflicting target identities fail closed.
    """
    if not isinstance(handle_secret, str) or len(handle_secret.strip()) < 32:
        raise ValueError("mobile handle secret unavailable")
    secret = handle_secret.strip()
    if not isinstance(projection, dict):
        raise ValueError("invalid projection")
    generation = projection.get("generation")
    generated = projection.get("generated_at_ms")
    expires = projection.get("expires_at_ms")
    now = int(time.time() * 1000)
    providers = projection.get("providers")
    if (type(generation) is not int or generation <= 0
            or type(generated) is not int or type(expires) is not int
            or not 0 < generated <= now < expires
            or not isinstance(providers, list)):
        raise ValueError("projection unavailable or stale")
    view = SimpleNamespace(generation=generation, expires_at_ms=expires,
                           providers=providers)
    targets = []
    for alias in CORE_HARNESSES:
        records = [(provider, model)
                   for provider in providers if isinstance(provider, dict)
                   and provider.get("enabled", True) is True
                   for model in (provider.get("models") or ())
                   if isinstance(model, dict) and model.get("alias") == alias]
        if len(records) != 1:
            continue
        provider, model = records[0]
        if not (provider.get("allow_agent_runtime") is True
                or model.get("allow_agent_runtime") is True):
            continue
        try:
            endpoint = resolve_projected_endpoint(view, alias)
        except ValueError:
            continue
        fingerprint = endpoint.artifact_fingerprint.strip().lower()
        model_handle = "model:v1:" + _opaque(
            secret, "assistx-mobile-model-handle-v1", fingerprint)
        identity = json.dumps([alias, endpoint.policy.node_id, endpoint.runtime_id,
                               endpoint.model_instance_id, endpoint.artifact_fingerprint],
                              ensure_ascii=False, separators=(",", ":"))
        target_handle = "target:v1:" + _opaque(
            secret, "assistx-mobile-harness-target-v1", identity)
        targets.append(MobileHarnessTarget(target_handle, model_handle, endpoint, generation))
    if len({target.target_handle for target in targets}) != len(targets):
        raise ValueError("ambiguous target identity")
    return tuple(targets)


def resolve_mobile_harness_target(projection, *, model_handle, target_handle, handle_secret):
    """Resolve both handles together. Never select a replica automatically."""
    if (not isinstance(model_handle, str) or not _MODEL.fullmatch(model_handle)
            or not isinstance(target_handle, str) or not _TARGET.fullmatch(target_handle)):
        raise ValueError("invalid mobile target selection")
    matches = [target for target in candidates(projection, handle_secret=handle_secret)
               if hmac.compare_digest(target.target_handle, target_handle)
               and hmac.compare_digest(target.model_handle, model_handle)]
    if len(matches) != 1:
        raise ValueError("selected harness target unavailable")
    return matches[0]


def public_candidate(target):
    """Safe selection metadata only; deliberately no agent-ready flag."""
    return {"target_handle": target.target_handle, "model_handle": target.model_handle,
            "profile": target.endpoint.policy.profile,
            "state": "candidate"}
