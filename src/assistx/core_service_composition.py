"""Explicit composition of the core executor and independently owned services.

No environment-selected imports, implicit grant creation, or test signer.
A trusted deployment must provide the external authority clients and the
serving-model tokenizer. The legacy executor remains unchanged when unbound.
"""
from cryptography.hazmat.primitives import serialization
from .core_endpoint_harnesses import resolve_projected_endpoint
from .core_executor_dispatch import CoreExecutorDispatch
from .core_physical_broker import CorePhysicalBroker, CoreBrokerHold
from .core_native_transport import CoreNativeTransport
from .core_witnessed_attempt import CoreWitnessedAttemptConsumer
from .core_witnessed_terminal import CoreWitnessedTerminalStore
from .executor_claims import read_claim_state,assert_claim_matches
from .owner_identity import canonical_identity

def compose_core_dispatch(*, authority, terminal_store, transport, resources,
        neo_factory, projection_loader, existing_claim_token, resource_guard,
        owner_check, count_tokens, evidence_reader, cancel_upstream, journal_factory=None):
    if (not isinstance(terminal_store, CoreWitnessedTerminalStore)
            or terminal_store.authority is not authority
            or not isinstance(transport,CoreNativeTransport)
            or not all(callable(x) for x in (neo_factory,projection_loader,existing_claim_token,
                resource_guard,owner_check,count_tokens,evidence_reader,cancel_upstream))):
        raise CoreBrokerHold("incomplete production composition")
    consumer=CoreWitnessedAttemptConsumer(authority)
    raw=lambda key:key.public_bytes(serialization.Encoding.Raw,serialization.PublicFormat.Raw)
    if len({raw(authority.verifier.public_key),raw(authority._witness_key),raw(transport.owner_key)})!=3:
        raise CoreBrokerHold("claim, witness and physical owner keys must differ")
    broker=CorePhysicalBroker(resources=resources,verifier=authority.verifier,
        neo_factory=neo_factory,projection_loader=projection_loader,resource_guard=resource_guard,
        owner_check=owner_check,consume_attempt=consumer,upstream=transport,
        persist_terminal=terminal_store.persist,verify_terminal=terminal_store.verify,
        cancel_upstream=cancel_upstream,count_tokens=count_tokens,return_physical_completion=True)

    def preflight(alias,projection):
        try:
            ep=resolve_projected_endpoint(projection,alias)
            fresh=projection_loader()
            if fresh.generation!=projection.generation or resolve_projected_endpoint(fresh,alias)!=ep:
                return False
            pin=transport.pins.get(alias)
            resource=broker.resources.get(ep.policy.resource_group)
            if (pin is None or resource is None or resource.ledger.runtime_id!=ep.runtime_id
                    or (pin.runtime_id,pin.model_instance_id,pin.artifact_fingerprint)!=
                    (ep.runtime_id,ep.model_instance_id,ep.artifact_fingerprint)
                    or resource_guard(ep,resource.ledger) is not True
                    or not resource.ledger.free_slots()):
                return False
            with terminal_store._anchored_read():
                pass
            return True
        except Exception:
            return False

    def issue(task_id,claim_id,agent_id,alias):
        projection=projection_loader()
        if not preflight(alias,projection):
            raise CoreBrokerHold("core endpoint no longer ready")
        token=existing_claim_token(task_id,claim_id,agent_id,alias,projection.generation)
        c=authority.verifier.decode(token,audience="assistx-executor")
        authority.verifier.decode(token,audience="auto-router")
        if (any(c.get(k)!=v for k,v in (("task_id",task_id),("claim_id",claim_id),
                ("agent_id",agent_id),("projection_generation",projection.generation)))
                or c.get("allowed_model_aliases")!=[alias]
                or not isinstance(c.get("scopes"),list)
                or not {"inference","complete"}<=set(c["scopes"])):
            raise CoreBrokerHold("existing claim token scope mismatch")
        state=read_claim_state(neo_factory,task_id)
        assert_claim_matches(c,state)
        if canonical_identity(c)!=canonical_identity(state):
            raise CoreBrokerHold("existing claim owner mismatch")
        return token

    def count(binding,messages):
        projection=projection_loader()
        matches=[]
        for alias in transport.pins:
            try:
                ep=resolve_projected_endpoint(projection,alias)
            except ValueError:
                continue
            if (ep.model_instance_id,ep.policy.profile)==(binding.model_handle,binding.profile):
                matches.append(ep)
        if len(matches)!=1:
            raise CoreBrokerHold("ambiguous serving tokenizer")
        return count_tokens(matches[0],messages)

    return CoreExecutorDispatch(issue,broker,evidence_reader,count,journal_factory,
                                authority.verifier,preflight,require_physical_completion=True,
                                projection_loader=projection_loader)
