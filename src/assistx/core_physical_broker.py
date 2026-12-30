"""Owner-side composition of the shared physical effect lease for core models.

This code cannot create a grant or sign an owner receipt. Trusted deployment
must provide a single authoritative, non-replayable attempt consumer across
all replicas, physical upstream attestation and independent terminal witness.
Never install a second ledger for the same physical resource group.
"""
import hashlib
import json
import math
import re
import time
from dataclasses import dataclass
from pathlib import Path
from .core_endpoint_harnesses import CORE_HARNESSES, resolve_projected_endpoint
from .executor_claims import assert_claim_matches, read_claim_state
from .executor_security import ExecutorTokenCodec
from .fleet_supply_effect_gate import current_supply_permits_effect
from .fleet_resource_slot_ledger import FencedSlotLedger
from .mobile_broker_admission import MobileAdmissionIdentity, MobileTarget
from .mobile_physical_execution import MobilePhysicalEffectLease, MobileTerminalObservation
from .model_specific_chat_adapter import decode_decision
from .owner_identity import canonical_identity


class CoreBrokerHold(RuntimeError):
    pass


def digest(domain, obj):
    raw = json.dumps(obj,sort_keys=True,separators=(",",":"),ensure_ascii=False,
                     allow_nan=False).encode("utf-8")
    return hashlib.sha256(domain.encode("ascii")+b"\0"+raw).hexdigest()


def unique_fields(pairs):
    obj={}
    for key,value in pairs:
        if key in obj:
            raise CoreBrokerHold("duplicate terminal field")
        obj[key]=value
    return obj


@dataclass(frozen=True)
class CoreAttempt:
    attempt_id: str
    request_sha256: str
    correlation_id: str
    round: int
    task_id: str
    claim_id: str
    agent_id: str
    projection_generation: int
    alias: str
    runtime_id: str
    model_instance_id: str
    artifact_fingerprint: str
    resource_group: str
    provider_model: str
    input_tokens: int
    output_tokens: int
    stable_request_id: str


@dataclass(frozen=True)
class GroupResource:
    ledger: FencedSlotLedger
    marker_directory: Path


class CorePhysicalBroker:
    def __init__(self, *, resources, verifier, neo_factory, projection_loader,
                 resource_guard, owner_check, consume_attempt, upstream,
                 persist_terminal, verify_terminal, cancel_upstream,
                 count_tokens, return_physical_completion=False):
        if (not isinstance(verifier,ExecutorTokenCodec) or verifier.public_key is None
                or not all(callable(x) for x in (neo_factory,projection_loader,
                    resource_guard,owner_check,consume_attempt,upstream,persist_terminal,
                    verify_terminal,cancel_upstream,count_tokens))):
            raise CoreBrokerHold("independent broker dependencies required")
        self.resources=dict(resources)
        paths=set()
        for group,res in self.resources.items():
            if (group not in {h.resource_group for h in CORE_HARNESSES.values()}
                    or not isinstance(res,GroupResource)
                    or not isinstance(res.ledger,FencedSlotLedger)
                    or not res.marker_directory.is_absolute()
                    or (group=="x1-370-shared" and res.ledger.capacity!=1)):
                raise CoreBrokerHold("invalid shared resource configuration")
            path=res.ledger.path.resolve()
            if path in paths:
                raise CoreBrokerHold("duplicate physical ledger configuration")
            paths.add(path)
        self.verifier=verifier
        self.neo_factory=neo_factory
        self.projection_loader=projection_loader
        self.resource_guard=resource_guard
        self.owner_check=owner_check
        self.consume_attempt=consume_attempt
        self.upstream=upstream
        self.persist_terminal=persist_terminal
        self.verify_terminal=verify_terminal
        self.cancel_upstream=cancel_upstream
        self.count_tokens=count_tokens
        if type(return_physical_completion) is not bool:
            raise CoreBrokerHold("invalid terminal evidence mode")
        self.return_physical_completion=return_physical_completion

    def __call__(self, token, model, payload, timeout, correlation_id, round_number):
        if (type(timeout) not in (int,float) or not math.isfinite(timeout) or timeout<=0
                or type(round_number) is not int or round_number<1):
            raise CoreBrokerHold("invalid call deadline or round")
        # Snapshot the supported wire; callback mutation cannot change the
        # already authorized request. Upstream receives only this snapshot.
        if type(payload) is not dict:
            raise CoreBrokerHold("invalid core request")
        wire=json.dumps(payload,sort_keys=True,separators=(",",":"),ensure_ascii=False,
                        allow_nan=False).encode()
        if len(wire)>1024*1024:
            raise CoreBrokerHold("core wire too large")
        request=json.loads(wire)
        projection=self.projection_loader()
        endpoint=resolve_projected_endpoint(projection,model.router_alias)
        policy=endpoint.policy
        resource=self.resources.get(policy.resource_group)
        if (resource is None or resource.ledger.runtime_id!=endpoint.runtime_id
                or model.projected_endpoint!=endpoint
                or model.binding.model_handle!=endpoint.model_instance_id
                or model.binding.profile!=policy.profile
                or model.provider_model!=policy.provider_model
                or request.get("model")!=policy.provider_model
                or request.get("stream") is not False
                or set(request)-{"model","messages","max_tokens","stream","temperature",
                                "reasoning_effort","chat_template_kwargs"}):
            raise CoreBrokerHold("exact physical target unavailable")
        messages=request.get("messages")
        output=request.get("max_tokens")
        if (not isinstance(messages,list) or not 1<=len(messages)<=16
                or any(type(m) is not dict or set(m)!={"role","content"}
                    or m["role"] not in {"system","user"} or type(m["content"]) is not str
                    for m in messages)
                or type(output) is not int or not 1<=output<=policy.output_ceiling):
            raise CoreBrokerHold("invalid core generation envelope")
        count=self.count_tokens(endpoint,messages)
        if (type(count) is not int or not 1<=count<=policy.input_ceiling
                or count+output>endpoint.context_window):
            raise CoreBrokerHold("core context exceeded")
        claims=self.verifier.decode(token,audience="assistx-executor")
        owner=canonical_identity(claims)
        generation=projection.generation
        expected="agentloop:"+hashlib.sha256(json.dumps(
            [claims["task_id"],claims["claim_id"],claims["agent_id"],generation],
            separators=(",",":")).encode()).hexdigest()
        if correlation_id!=expected:
            raise CoreBrokerHold("claim correlation mismatch")
        deadline=time.monotonic()+min(timeout,policy.wall_seconds)
        def current():
            if time.monotonic()>=deadline:
                raise CoreBrokerHold("core deadline expired")
            c=self.verifier.decode(token,audience="assistx-executor")
            if (c!=claims or type(c.get("projection_generation")) is not int
                    or c["projection_generation"]!=generation
                    or not isinstance(c.get("allowed_model_aliases"),list)
                    or endpoint.alias not in c["allowed_model_aliases"]
                    or not isinstance(c.get("scopes"),list) or "inference" not in c["scopes"]
                    or any(type(c.get(k)) is not int for k in
                           ("max_attempts","max_input_tokens","max_output_tokens"))
                    or round_number>min(c["max_attempts"],policy.rounds)
                    or count>c["max_input_tokens"] or output>c["max_output_tokens"]):
                raise CoreBrokerHold("claim scope unavailable")
            state=read_claim_state(self.neo_factory,c["task_id"])
            assert_claim_matches(c,state)
            if canonical_identity(state)!=owner:
                raise CoreBrokerHold("claim owner changed")
            fresh=self.projection_loader()
            if fresh.generation!=generation or resolve_projected_endpoint(fresh,endpoint.alias)!=endpoint:
                raise CoreBrokerHold("projected physical identity changed")
            neo=self.neo_factory()
            try:
                if current_supply_permits_effect(neo,fresh).allowed is not True:
                    raise CoreBrokerHold("work supply unavailable")
            finally:
                neo.close()
            if self.resource_guard(endpoint,resource.ledger) is not True:
                raise CoreBrokerHold("physical resource unavailable")
        current()
        # Stable across token refresh and request mutation. The shared owner
        # attempt consumer must also fence Task/claim changes and rollback.
        attempt_id=digest("core-attempt-v1",[owner,claims["task_id"],claims["claim_id"],
                                             generation,correlation_id,round_number])
        request_sha=hashlib.sha256(wire).hexdigest()
        attempt=CoreAttempt(attempt_id,request_sha,correlation_id,round_number,
                            claims["task_id"],claims["claim_id"],claims["agent_id"],
                            generation,endpoint.alias,endpoint.runtime_id,
                            endpoint.model_instance_id,endpoint.artifact_fingerprint,
                            policy.resource_group,policy.provider_model,count,output,
                            "core-round:"+digest("core-round-v1",[owner,claims["task_id"],round_number]))
        identity=MobileAdmissionIdentity(
            digest("core-reservation-v1",[owner,claims["task_id"]]),
            digest("core-plan-v1",attempt.__dict__),
            digest("core-principal-v1",owner),
            digest("core-claim-v1",[claims[k] for k in ("task_id","claim_id","agent_id","jti","exp")]))
        ledger=resource.ledger
        target=MobileTarget(endpoint.runtime_id,ledger.generation,endpoint.artifact_fingerprint)
        # The independently provisioned resource generation is distinct from
        # the projection generation, and must be checked by owner_check.
        lease=ledger.acquire(claims["task_id"],claims["claim_id"],
                             duration_ms=25000,allow_expired_reclaim=False)
        def owner_guard(*args):
            current()
            return self.owner_check(attempt,endpoint,*args) is True
        # If constructing the effect fails, retain the slot for owner
        # reconciliation: another inflight marker may already exist.
        with MobilePhysicalEffectLease(
            ledger=ledger,lease=lease,target=target,identity=identity,
            marker_directory=resource.marker_directory,owner_check=owner_guard,
            persist_terminal=lambda *args:self.persist_terminal(attempt,*args),
            verify_terminal=lambda *args:self.verify_terminal(attempt,*args),
            cancel_upstream=self.cancel_upstream) as effect:
            current()
            if self.consume_attempt(token,attempt,identity,effect.binding) is not True:
                raise CoreBrokerHold("independent attempt spend denied")
            cancel=effect.begin_effect()
            terminal,raw=self.upstream(endpoint,attempt,wire,effect.execution_id,
                                       effect.lease,deadline,cancel)
            if (not isinstance(terminal,MobileTerminalObservation)
                    or not isinstance(raw,bytes) or not 1<=len(raw)<=8*1024*1024):
                raise CoreBrokerHold("native terminal unavailable")
            parsed=json.loads(raw,object_pairs_hook=unique_fields)
            if not isinstance(parsed,dict) or parsed.get("model")!=policy.provider_model:
                raise CoreBrokerHold("terminal model mismatch")
            choices=parsed.get("choices")
            if (not isinstance(choices,list) or len(choices)!=1
                    or not isinstance(choices[0],dict)
                    or choices[0].get("finish_reason")!=terminal.finish_reason):
                raise CoreBrokerHold("native terminal finish mismatch")
            # Persist terminal bytes before release even when the final answer
            # is invalid; the caller receives only a valid structured decision.
            current()
            receipt=effect.finish(terminal,raw)
            current()
            decode_decision(parsed,policy.provider_model)
            if self.return_physical_completion:
                from .core_physical_completion import from_verified_terminal
                return from_verified_terminal(parsed,endpoint,attempt,terminal,receipt)
            return parsed
