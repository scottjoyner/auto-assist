"""Claim-bound bridge for the model-specific read-only execution kernel.

This module consumes an existing signed task credential, never mints one.
The broker must provide independently authorized exact-model invocation;
a live claim or a fresh projection alone is not a physical slot grant.
"""
from dataclasses import dataclass, replace
import hashlib
import json
import time
from typing import Callable

from .model_specific_agent_loop import Binding, PROFILES, Result, run_loop
from .model_specific_chat_adapter import ChatAdapter
from .core_endpoint_harnesses import (ProjectedEndpoint, match_core_harness,
                                     resolve_projected_endpoint, plan_core_endpoint)


@dataclass(frozen=True)
class ClaimedModel:
    binding: Binding
    router_alias: str
    provider_model: str
    max_input_tokens: int
    projected_endpoint: ProjectedEndpoint | None = None


def _positive(value):
    return type(value) is int and value > 0


def _strings(value):
    return set(value) if isinstance(value, list) and all(isinstance(x, str) for x in value) else set()


def run_claimed_model_loop(*, token: str, model: ClaimedModel, request: str,
                           task_id: str, claim_id: str, agent_id: str,
                           projection, neo_factory: Callable,
                           broker: Callable, evidence_reader: Callable,
                           count_tokens: Callable, journal_factory: Callable | None = None,
                           codec=None, clock=time.monotonic,
                           wall_seconds: int = 300) -> Result:
    """Execute at most one bounded loop for the exact live task claim.

    broker(token, model, payload, timeout_seconds, correlation_id, round)
    MUST spend an independently governed attempt/physical slot grant and return
    the exact provider completion, not a generic auto-selected response.
    evidence_reader(token, task_id, tool, query, timeout_seconds) MUST independently
    enforce task/owner scoped access. Both are trusted composition dependencies.
    journal_factory(identity) MUST atomically reserve a never-before-used run and
    return a durable metadata sink; interrupted runs must not be replayed.
    """
    from .executor_security import ExecutorTokenCodec
    from .executor_claims import read_claim_state, assert_claim_matches
    from .fleet_supply_effect_gate import current_supply_permits_effect

    if (not isinstance(model, ClaimedModel) or model.binding.profile not in PROFILES
            or not all(isinstance(x, str) and 1 <= len(x) <= 256 for x in
                       (task_id, claim_id, agent_id, model.binding.model_handle,
                        model.router_alias, model.provider_model))
            or not _positive(model.max_input_tokens)
            or type(wall_seconds) is not int or not 1 <= wall_seconds <= 900):
        raise ValueError("invalid claimed loop binding")
    endpoint = match_core_harness(model.router_alias, model.provider_model, model.binding.profile)
    resolved = None
    if endpoint is not None:
        resolved = resolve_projected_endpoint(projection, model.router_alias)
        if model.binding.model_handle != resolved.model_instance_id:
            raise ValueError("core model instance mismatch")
        if model.projected_endpoint is not None and model.projected_endpoint != resolved:
            raise ValueError("core physical binding mismatch")
        # Pass the exact independently projected runtime, instance and artifact
        # to the authorized broker; do not make it infer these from an alias.
        model = replace(model, projected_endpoint=resolved)
        wall_seconds = min(wall_seconds, endpoint.wall_seconds)
    if not isinstance(token, str) or not token:
        raise ValueError("signed task credential required")
    verifier = codec or ExecutorTokenCodec.verifier_from_env()
    deadline = clock() + wall_seconds
    generation = projection.generation
    identity = {"task_id":task_id,"claim_id":claim_id,"agent_id":agent_id,
                "projection_generation":generation,"model_handle":model.binding.model_handle,
                "profile":model.binding.profile}
    # One run per claim, independent of token refresh, profile or model choice.
    run_id = "agentloop:" + hashlib.sha256(json.dumps(
        [task_id,claim_id,agent_id,generation], separators=(",",":")).encode()).hexdigest()
    identity["correlation_id"] = run_id

    def authority(operation):
        try:
            if clock() >= deadline:
                return None
            if resolved is not None and resolve_projected_endpoint(projection, model.router_alias) != resolved:
                return None
            claims = verifier.decode(token, audience="assistx-executor")
            # Existing issuer signs both audiences. Never exchange or mint a
            # broader token in the worker. Dedicated one-shot mobile artifact
            # credentials are not a general-purpose agent loop grant.
            router_claims = verifier.decode(token, audience="auto-router")
            if claims != router_claims or "mobile_artifact_scope" in claims:
                return None
            from .owner_identity import task_owner
            if task_owner(claims, strict=True) != task_owner(router_claims, strict=True):
                return None
            if any(claims.get(key) != identity[key] for key in
                   ("task_id","claim_id","agent_id","projection_generation")):
                return None
            if model.router_alias not in _strings(claims.get("allowed_model_aliases")):
                return None
            scopes = _strings(claims.get("scopes"))
            if "inference" not in scopes:
                return None
            if not _positive(claims.get("max_attempts")) or not _positive(claims.get("max_input_tokens")) or not _positive(claims.get("max_output_tokens")):
                return None
            if operation == "deliver" and "complete" not in scopes:
                return None
            if operation not in ("inference","deliver"):
                if "context" not in scopes or operation not in _strings(claims.get("allowed_tools")):
                    return None
            state = read_claim_state(neo_factory,task_id)
            assert_claim_matches(claims,state)
            # The shared broker is owner-bound even if legacy task routes
            # happen to be running without global owner enforcement.
            if task_owner(claims,strict=True)!=task_owner(state,strict=True):
                return None
            if state.get("kind")=="mobile_model_inference_v1":
                return None
            if (type(claims.get("exp")) is not int or
                type(state.get("projection_expires_at_ts")) is not int or
                claims["exp"]*1000>state["projection_expires_at_ts"]):
                return None
            neo = neo_factory()
            try:
                if current_supply_permits_effect(neo,projection).allowed is not True:
                    return None
            finally:
                neo.close()
            return claims
        except Exception:
            return None

    initial = authority("inference")
    if initial is None:
        return Result("denied","",0)
    profile = PROFILES[model.binding.profile]
    if endpoint is None and initial["max_output_tokens"] < profile.output_tokens:
        return Result("denied","",0)
    max_rounds = min(profile.rounds, initial["max_attempts"])
    budget = min(model.max_input_tokens,initial["max_input_tokens"])
    output_budget = profile.output_tokens
    if endpoint is not None:
        output_budget = min(output_budget, endpoint.output_ceiling, initial["max_output_tokens"], resolved.context_window-1)
        max_rounds = min(max_rounds, endpoint.rounds)
        budget = min(budget, endpoint.input_ceiling, resolved.context_window-output_budget)
    if journal_factory is None:
        from .model_specific_graph_journal import reserve_graph_journal
        journal_factory = lambda run_identity: reserve_graph_journal(neo_factory, run_identity)
    journal = journal_factory(identity)
    if not callable(journal):
        raise RuntimeError("durable run journal required")
    attempts = 0

    def authorize(binding, operation):
        return binding == model.binding and authority(operation) is not None

    def transport(binding,payload):
        nonlocal attempts
        claims = authority("inference")
        if (binding != model.binding or claims is None or attempts >= max_rounds
                or attempts >= claims["max_attempts"] or payload.get("max_tokens",0) > claims["max_output_tokens"]):
            raise PermissionError("inference authority unavailable")
        # Do not create or refresh a credential on failure. Broker owns spend.
        attempts += 1
        remaining = deadline-clock()
        if remaining <= 0:
            raise TimeoutError("loop deadline")
        return broker(token,model,payload,remaining,run_id,attempts)

    def read_tool(binding,tool,query):
        if not authorize(binding,tool):
            raise PermissionError("context authority unavailable")
        remaining = deadline-clock()
        if remaining <= 0:
            raise TimeoutError("loop deadline")
        return evidence_reader(token,task_id,tool,query,remaining)

    def live_count(binding,messages):
        claims=authority("inference")
        if claims is None or binding!=model.binding:
            raise PermissionError("live token budget unavailable")
        count=count_tokens(binding,messages)
        if type(count) is not int or not 0<count<=min(budget,claims["max_input_tokens"]):
            raise ValueError("live input budget exceeded")
        return count
    adapter = ChatAdapter(model.binding,model.provider_model,transport,budget,live_count)
    return run_loop(model.binding,request,run_id,authorize=authorize,invoke=adapter,
                    read_tool=read_tool,emit=journal,max_rounds=max_rounds,
                    max_output_tokens=output_budget)


def run_core_claimed_task(*, token: str, task_family: str, request: str,
                          task_id: str, claim_id: str, agent_id: str,
                          projection, neo_factory: Callable, broker: Callable,
                          evidence_reader: Callable, count_tokens: Callable,
                          requested_alias=None, busy_groups=(), dispatch_counts=None,
                          journal_factory=None, codec=None, clock=time.monotonic,
                          wall_seconds=300) -> Result:
    """Scheduler-facing entry point. One existing claim, one exact core model.

    Only the signed claim determines permitted aliases. Busy groups and dispatch
    counts are selection hints, not grants. The broker must independently fence
    resource ownership and spend before forwarding each model invocation.
    """
    from .executor_security import ExecutorTokenCodec
    try:
        verifier = codec or ExecutorTokenCodec.verifier_from_env()
        claims = verifier.decode(token, audience="assistx-executor")
        if (any(claims.get(key) != value for key,value in
                (("task_id",task_id),("claim_id",claim_id),("agent_id",agent_id),
                 ("projection_generation",projection.generation)))
                or "inference" not in _strings(claims.get("scopes"))):
            return Result("denied","",0)
        endpoint = plan_core_endpoint(
            projection, task_family=task_family,
            allowed_aliases=_strings(claims.get("allowed_model_aliases")),
            requested_alias=requested_alias, busy_groups=busy_groups,
            dispatch_counts=dispatch_counts)
    except Exception:
        return Result("denied","",0)
    if endpoint is None:
        return Result("denied","",0)
    model = ClaimedModel(Binding(endpoint.model_instance_id, endpoint.policy.profile),
                         endpoint.alias, endpoint.policy.provider_model,
                         endpoint.policy.input_ceiling, endpoint)
    return run_claimed_model_loop(
        token=token, model=model, request=request, task_id=task_id,
        claim_id=claim_id, agent_id=agent_id, projection=projection,
        neo_factory=neo_factory, broker=broker, evidence_reader=evidence_reader,
        count_tokens=count_tokens, journal_factory=journal_factory,
        codec=verifier, clock=clock, wall_seconds=wall_seconds)
