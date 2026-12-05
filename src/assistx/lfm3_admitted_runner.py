"""Admission-aware standard agent runner boundary.

No direct endpoint transport. The trusted broker must acquire an authoritative
slot and return actual runtime identity. This module does not create admission,
leases, policy, or broker credentials. No production broker is installed here.
"""
from dataclasses import dataclass
import re
import time
from typing import Callable

from .lfm3_agent_canary import Tool, ToolUnavailable, parse_json, final_answer
from .lfm3_standard_agent import NEXT, Limits, run_standard_agent
from .lfm3_agent_verification import integer_range_task, parse_integer_result, verify_integer_range
from .lfm3_route_guard import route_constraints, render_guarded
from .lfm3_knowledge_evidence import knowledge_topic, render_knowledge
from .lfm3_exact_tools import ExactTools


class AdmissionUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class RuntimePin:
    node_id: str
    runtime_instance_id: str
    model_instance_id: str
    artifact_fingerprint: str

    def __post_init__(self):
        if not all(isinstance(v, str) and v.strip() for v in (
                self.node_id, self.runtime_instance_id, self.model_instance_id)):
            raise ValueError("invalid identity")
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", self.artifact_fingerprint):
            raise ValueError("invalid artifact fingerprint")


@dataclass(frozen=True)
class AdmittedTarget:
    pin: RuntimePin
    provider_model: str
    generation: int
    expires_at_ms: int


def resolve_target(projection, policy, pin, *, now_ms=None):
    """Resolve only trusted, fresh server-local projection and node policy."""
    now = int(time.time()*1000) if now_ms is None else now_ms
    if not isinstance(projection, dict) or projection.get("source") != "assistx" or projection.get("schema_version") != "2":
        raise AdmissionUnavailable("projection unavailable")
    expiry = projection.get("expires_at_ms")
    generated = projection.get("generated_at_ms")
    generation = projection.get("generation")
    if (type(expiry) is not int or expiry <= now or type(generated) is not int
            or generated > now or type(generation) is not int or generation <= 0):
        raise AdmissionUnavailable("projection stale")
    p = policy.get(pin.node_id, {})
    if p.get("allow_agent_runtime") is not True or p.get("worker_mode") in (None, "", "observer_only"):
        raise AdmissionUnavailable("node policy denies agent runtime")
    matches = []
    for provider in projection.get("providers", []):
        if not isinstance(provider, dict) or provider.get("enabled") is not True:
            continue
        if provider.get("node_id") != pin.node_id or provider.get("runtime_instance_id") != pin.runtime_instance_id:
            continue
        if provider.get("quota_class") != "local" or type(provider.get("parallel_slots")) is not int or provider["parallel_slots"] <= 0:
            continue
        for model in provider.get("models", []):
            if not isinstance(model, dict):
                continue
            if model.get("model_instance_id") != pin.model_instance_id or model.get("artifact_fingerprint") != pin.artifact_fingerprint:
                continue
            capabilities = model.get("capabilities")
            alias = model.get("provider_model")
            # Explicit qualification is required; chat alone is insufficient.
            if (not isinstance(capabilities, list) or not {"chat","local_only","structured_output","thinking_control"} <= set(capabilities)
                    or not isinstance(alias, str) or not alias.strip()):
                continue
            matches.append(AdmittedTarget(pin, alias, generation, expiry))
    if len(matches) != 1:
        raise AdmissionUnavailable("qualified runtime unavailable or ambiguous")
    return matches[0]


@dataclass(frozen=True)
class BrokerResult:
    """Trusted broker receipt, not a provider/model-generated assertion."""
    target: AdmittedTarget
    content: str
    finish_reason: str
    slot_receipt: str
    reasoning_present: bool


class AdmittedRunner:
    def __init__(self, *, controller: RuntimePin, worker: RuntimePin,
                 projection: Callable, policy: Callable, broker: Callable,
                 evidence_tools: dict[str, Tool], broker_ready: Callable | None = None,
                 exact_tools: ExactTools | None = None, heavy_delegate: Callable | None = None):
        if (controller.node_id == worker.node_id or
                controller.runtime_instance_id == worker.runtime_instance_id):
            raise ValueError("controller and worker must be separate nodes")
        if not set(evidence_tools) <= {"fleet_status", "runtime_health", "sync_receipts", "knowledge_search", "storage_inventory", "compute_inventory"}:
            raise ValueError("unsupported evidence tool")
        self.controller, self.worker = controller, worker
        self.projection, self.policy, self.broker = projection, policy, broker
        self.evidence_tools = dict(evidence_tools)
        self.broker_ready = broker_ready
        self.heavy_delegate = heavy_delegate
        self.exact_tools = ExactTools() if exact_tools is None else exact_tools
        if not isinstance(self.exact_tools,ExactTools):
            raise ValueError("invalid trusted exact tool registry")

    def _target(self, pin):
        try:
            return resolve_target(self.projection(), self.policy(), pin)
        except Exception as exc:
            raise AdmissionUnavailable("runtime admission unavailable") from exc

    def ready(self):
        try:
            targets = (self._target(self.controller), self._target(self.worker))
            return self.broker_ready is None or all(self.broker_ready(t) is True for t in targets)
        except Exception:
            return False

    def _complete(self, pin, system, query, schema, *, expected_target=None):
        # Recheck before EVERY call and bind the whole turn to its initial
        # generation/model identity; a fresh but different generation is drift.
        target = self._target(pin)
        if expected_target is not None and target != expected_target:
            raise ToolUnavailable("identity_mismatch")
        result = self.broker(target, {
            "model": target.provider_model,
            "messages": [{"role":"system","content":system},{"role":"user","content":query}],
            "temperature":0, "max_tokens":256, "stream":False,
            "chat_template_kwargs":{"enable_thinking":False},
            "response_format":{"type":"json_schema","json_schema":{"name":"agent_contract","strict":True,"schema":schema}},
        })
        if (not isinstance(result, BrokerResult) or result.target != target or
                not isinstance(result.slot_receipt,str) or not result.slot_receipt.strip()):
            raise ToolUnavailable("identity_mismatch")
        fresh = self._target(pin)
        if fresh != target or (expected_target is not None and fresh != expected_target):
            raise ToolUnavailable("identity_mismatch")
        if result.finish_reason != "stop":
            raise ToolUnavailable("incomplete")
        if result.reasoning_present is not False or not isinstance(result.content,str) or re.search(r"<\s*/?\s*(think|analysis|reasoning)\b",result.content,re.I):
            raise ToolUnavailable("reasoning_rejected")
        parse_json(result.content)
        return result.content

    @staticmethod
    def _schema(key, prop):
        return {"type":"object","properties":{key:prop},"required":[key],"additionalProperties":False}

    def run_exact_filter(self, principal, grant):
        # Trusted server interface only; not a mobile or model tool action.
        return self.exact_tools.filter(principal,grant)

    def historical_exact_filter(self, principal, grant):
        return self.exact_tools.historical_filter(principal,grant)

    def __call__(self, query):
        # Exact arithmetic does not require a model or fleet admission.
        # Authentication still belongs to the caller/server.
        exact=self.exact_tools.direct_answer(query)
        if exact is not None:
            return exact
        # Pin both approved runtime generations for the complete turn. A later
        # valid projection is not permission to silently continue on a new epoch.
        controller_target = self._target(self.controller)
        worker_target = self._target(self.worker)
        if self.broker_ready is not None:
            try:
                if (self.broker_ready(controller_target) is not True
                        or self.broker_ready(worker_target) is not True):
                    raise AdmissionUnavailable("runner not ready")
            except AdmissionUnavailable:
                raise
            except Exception as exc:
                raise AdmissionUnavailable("runner not ready") from exc
        def model(system, payload):
            if system == NEXT:
                schema = self._schema("action", {"type":"string","enum":list(parse_json(payload)["available"])})
            else:
                schema = self._schema("answer", {"type":"string"})
            return self._complete(self.controller,system,payload,schema,
                                  expected_target=controller_target)
        def delegate(args):
            task = integer_range_task(args["task"])
            if task is not None:
                first,last,_,_ = task
                content = self._complete(self.worker,
                    "Return only integer_result. Inclusive sum = (last-first+1)*(first+last)/2.",
                    f"Sum every integer from {first} through {last}.",
                    self._schema("integer_result", {"type":"integer"}),
                    expected_target=worker_target)
                return {"integer_result":parse_integer_result(content)}
            if self.heavy_delegate is not None:
                target = self._target(self.worker)
                if target != worker_target:
                    raise ToolUnavailable("identity_mismatch")
                evidence = self.heavy_delegate(target, args["task"])
                if (self._target(self.worker) != worker_target
                        or self._target(self.controller) != controller_target
                        or not isinstance(evidence, dict)):
                    raise ToolUnavailable("identity_mismatch")
                return evidence
            content = self._complete(self.worker,"Answer directly as JSON with one answer string.",
                args["task"],self._schema("answer",{"type":"string"}),
                expected_target=worker_target)
            return {"answer":final_answer(content)}
        tools = {**self.evidence_tools, "delegate":Tool("Delegate to the admitted worker",delegate)}
        required, excluded = route_constraints(query)
        if knowledge_topic(query) is not None:
            required = ("knowledge_search",)
        delegated_renderer = None
        if self.heavy_delegate is not None:
            from .heavy_delegation_adapter import render_delegated_result
            delegated_renderer = render_delegated_result
        result = run_standard_agent(query,model,tools,verifier=verify_integer_range,
                    limits=Limits(max_tools=min(4,max(3,len(required)))), required_actions=required,
                    evidence_renderer=render_knowledge if knowledge_topic(query) is not None else render_guarded,
                    delegated_renderer=delegated_renderer,
                    deterministic_required=True, excluded_actions=excluded)
        # If either approved identity vanished during the turn, do not publish
        # an apparently completed response.
        if self._target(self.controller) != controller_target or self._target(self.worker) != worker_target:
            raise AdmissionUnavailable("runtime identity changed during request")
        return result
