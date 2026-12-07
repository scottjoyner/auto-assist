"""Composition boundary for continuous core-model tasks.

Only a trusted deployment may supply the existing-claim token issuer and an
independently qualified, ambiguity-fenced physical broker. No default direct
HTTP transport, grant creation, or fallback is provided.
"""
from dataclasses import dataclass
import hashlib
from typing import Callable
from .core_endpoint_harnesses import CORE_HARNESSES, resolve_projected_endpoint
from .model_specific_claim_runner import run_core_claimed_task

DEFAULT_FAMILY = {
    "local/inkling-2-mini": "engineering",
    "local/qwen4-35b-a3b": "reasoning",
    "local/qwen4-35b-a3b-strata": "reasoning",
    "local/qwen4-35b-a3b-strata-compact": "reasoning",
    "local/xwing-qwen4-35b-a3b-strata-compact": "reasoning",
    "local/xwing-inkling-2-mini": "specialist",
    "local/deathstar-lfm3-omni-2b-q8": "interactive",
    "local/macbook-air-lfm3-omni-2b": "classification",
}

@dataclass(frozen=True)
class CoreExecutorDispatch:
    issue_existing_claim_token: Callable
    broker: Callable
    evidence_reader: Callable
    count_tokens: Callable
    journal_factory: Callable | None = None
    codec: object | None = None
    preflight: Callable | None = None
    require_physical_completion: bool = False
    projection_loader: Callable | None = None

    def __call__(self, *, alias, task_family, request, task_id, claim_id,
                 agent_id, projection, neo_factory, cancel_event, wall_seconds):
        endpoint = resolve_projected_endpoint(projection, alias)
        def check_cancel():
            if cancel_event.is_set():
                raise PermissionError("core dispatch cancelled")
        def check_projection():
            fresh = self.projection_loader() if self.projection_loader is not None else projection
            if (fresh.generation != projection.generation
                    or fresh.revision != projection.revision
                    or resolve_projected_endpoint(fresh, alias) != endpoint):
                raise PermissionError("core endpoint projection changed")
        check_cancel()
        check_projection()
        check_cancel()
        token = self.issue_existing_claim_token(task_id, claim_id, agent_id, alias)
        check_cancel()
        from .core_physical_completion import PhysicalCompletion,validate_completion
        physical = {}
        seen_ids = set()
        def broker(*args):
            check_cancel()
            response = self.broker(*args)
            check_cancel()
            if type(response) is PhysicalCompletion:
                payload, evidence = validate_completion(response,endpoint,args[-2],args[-1])
                eid=evidence["physical_execution_id"]
                if eid in seen_ids or args[-1] in physical:
                    raise ValueError("duplicate physical execution identity")
                seen_ids.add(eid)
                physical[args[-1]]=evidence
                return payload
            if self.require_physical_completion:
                raise ValueError("witnessed physical completion required")
            return response

        def journal_factory(identity):
            if self.journal_factory is None:
                from .model_specific_graph_journal import reserve_graph_journal
                sink=reserve_graph_journal(neo_factory,identity)
            else:
                sink=self.journal_factory(identity)
            if not callable(sink):
                raise RuntimeError("durable journal required")
            def emit(event):
                if event.get("stage")=="inference_completed":
                    evidence=physical.get(event.get("round"))
                    if evidence is not None:
                        from copy import deepcopy
                        if evidence["correlation_id"]!=identity["correlation_id"] or evidence["correlation_id"]!=event.get("correlation_id"):
                            raise ValueError("physical completion correlation mismatch")
                        event={**event,"physical_completion_evidence":deepcopy(evidence)}
                    elif self.require_physical_completion:
                        raise ValueError("physical completion missing")
                sink(event)
            return emit
        def evidence(*args):
            check_cancel()
            value = self.evidence_reader(*args)
            check_cancel()
            return value
        result = run_core_claimed_task(
            token=token, task_family=task_family or DEFAULT_FAMILY[alias],
            requested_alias=alias, request=request, task_id=task_id,
            claim_id=claim_id, agent_id=agent_id, projection=projection,
            neo_factory=neo_factory, broker=broker, evidence_reader=evidence,
            count_tokens=self.count_tokens, journal_factory=journal_factory,
            codec=self.codec, wall_seconds=min(wall_seconds,endpoint.policy.wall_seconds))
        check_cancel()
        if result.status != "completed" or not result.text.strip():
            # No FAILED/DONE commit or legacy fallback on uncertain effects.
            return None
        check_projection()
        check_cancel()
        return {
            "content": result.text, "exit_code": 0, "model": alias,
            "provider_model": endpoint.policy.provider_model,
            "node_id": endpoint.policy.node_id,
            "runtime_instance_id": endpoint.runtime_id,
            "model_instance_id": endpoint.model_instance_id,
            "artifact_fingerprint": endpoint.artifact_fingerprint,
            "content_sha256": hashlib.sha256(result.text.encode("utf-8")).hexdigest(),
            "harness_rounds": result.rounds,
            "execution_path": "claim_bound_core_harness",
        }
