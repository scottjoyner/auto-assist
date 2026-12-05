"""Composition boundary for continuous core-model tasks.

Only a trusted deployment may supply the existing-claim token issuer and an
independently qualified, ambiguity-fenced physical broker. No default direct
HTTP transport, grant creation, or fallback is provided.
"""
from dataclasses import dataclass
import hashlib
from copy import deepcopy
from typing import Callable
from .core_endpoint_harnesses import CORE_HARNESSES, resolve_projected_endpoint
from .model_specific_claim_runner import run_core_claimed_task
from .core_completion_evidence import BrokerCompletion, validate_broker_completion

DEFAULT_FAMILY = {
    "local/inkling-2-mini": "engineering",
    "local/qwen4-35b-a3b": "reasoning",
    "local/ornith-1.5-35b": "specialist",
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
    require_completion_evidence: bool = False

    def __call__(self, *, alias, task_family, request, task_id, claim_id,
                 agent_id, projection, neo_factory, cancel_event, wall_seconds):
        if type(self.require_completion_evidence) is not bool:
            raise ValueError("explicit completion evidence policy required")
        endpoint = resolve_projected_endpoint(projection, alias)
        receipts = []
        router_ids = set()
        receipts_by_round = {}
        def check_cancel():
            if cancel_event.is_set():
                raise PermissionError("core dispatch cancelled")
        check_cancel()
        token = self.issue_existing_claim_token(task_id, claim_id, agent_id)
        check_cancel()
        def broker(token, model, payload, timeout, cid, round_number):
            check_cancel()
            response = self.broker(token, model, payload, timeout, cid, round_number)
            check_cancel()
            if type(response) is BrokerCompletion:
                if model.projected_endpoint != endpoint:
                    raise ValueError("core broker binding changed")
                completion, receipt = validate_broker_completion(response, endpoint, cid, round_number)
                if receipt["router_request_id"] in router_ids:
                    raise ValueError("duplicate router execution identity")
                router_ids.add(receipt["router_request_id"])
                receipts.append(receipt)
                receipts_by_round[round_number] = receipt
                return completion
            if self.require_completion_evidence:
                raise ValueError("terminal broker evidence unavailable")
            # A legacy qualified broker can still return provider JSON, but
            # no router attribution is inferred from that response.
            return response
        def evidence(*args):
            check_cancel()
            value = self.evidence_reader(*args)
            check_cancel()
            return value
        def journal_factory(identity):
            if self.journal_factory is None:
                from .model_specific_graph_journal import reserve_graph_journal
                sink = reserve_graph_journal(neo_factory, identity)
            else:
                sink = self.journal_factory(identity)
            if not callable(sink):
                raise RuntimeError("durable run journal required")
            def emit(event):
                # Publish only after ChatAdapter has decoded a valid decision.
                # The existing journal's acknowledged write is the fence.
                if event.get("stage") == "inference_completed":
                    receipt = receipts_by_round.get(event.get("round"))
                    if receipt is not None:
                        if (receipt["correlation_id"] != identity["correlation_id"]
                                or receipt["correlation_id"] != event.get("correlation_id")
                                or receipt["model_instance_id"] != event.get("model_handle")):
                            raise ValueError("journal receipt binding mismatch")
                        event = {**event, "completion_evidence": deepcopy(receipt)}
                    elif self.require_completion_evidence:
                        raise ValueError("journal completion evidence unavailable")
                sink(event)
            return emit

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
        if resolve_projected_endpoint(projection,alias) != endpoint:
            return None
        complete_evidence = len(receipts) == result.rounds and result.rounds > 0
        if self.require_completion_evidence and not complete_evidence:
            return None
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
            "execution_attribution_source": "trusted_broker_reported_completion" if complete_evidence else "projected_binding_only",
            "hardware_attested": False,
            "completion_evidence_rounds": len(receipts),
            "completion_evidence": receipts if complete_evidence else None,
        }
