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



def compose_core_recovery(dispatch, *, validate_answer, attest_release):
    """Opt-in trusted recovery using the *existing* reviewed physical broker.

    The application must independently provision semantic validation and an
    owner service that signs release/quiescence observations under the same
    physical owner key as native transport. No HTTP endpoint, token issuance,
    fallback, inference, grant provisioning or slot mutation is supplied.
    """
    from .core_startup import _validate
    from .core_graph_delivery import complete_recovered_core_task
    from .core_native_transport import CoreSlotReconciliationVerifier
    from .core_physical_broker import CoreAttempt
    from .inference_attempt_ledger import AttemptDenied
    _validate(dispatch)
    if not callable(validate_answer) or not callable(attest_release):
        raise CoreBrokerHold("independent recovery services required")
    broker=dispatch.broker;transport=broker.upstream;store=broker.persist_terminal.__self__
    owner_key=transport.owner_key
    resources=dict(broker.resources);pins=dict(transport.pins)

    def recover(*,attempt,terminal,token):
        _validate(dispatch)
        if (dispatch.broker is not broker or broker.upstream is not transport
                or broker.persist_terminal.__self__ is not store or transport.owner_key is not owner_key
                or not isinstance(attempt,CoreAttempt)):
            raise AttemptDenied("recovery composition changed")
        projection=dispatch.projection_loader()
        endpoint=resolve_projected_endpoint(projection,attempt.alias)
        pin=pins.get(attempt.alias);resource=resources.get(endpoint.policy.resource_group)
        if (pin is None or resource is None or transport.pins.get(attempt.alias)!=pin
                or broker.resources.get(endpoint.policy.resource_group)!=resource
                or resource.ledger.runtime_id!=endpoint.runtime_id
                or (pin.runtime_id,pin.model_instance_id,pin.artifact_fingerprint)!=(
                    endpoint.runtime_id,endpoint.model_instance_id,endpoint.artifact_fingerprint)
                or attempt.resource_group!=endpoint.policy.resource_group):
            raise AttemptDenied("recovery physical pin unavailable")
        verifier=CoreSlotReconciliationVerifier(ledger=resource.ledger,
                    marker_directory=resource.marker_directory,terminal_store=store,
                    owner_key=owner_key,attest=lambda body,deadline:attest_release(pin,body,deadline))
        def validate_current(a,n,c):
            fresh=dispatch.projection_loader()
            if (fresh.generation!=projection.generation or fresh.revision!=projection.revision
                    or resolve_projected_endpoint(fresh,a.alias)!=endpoint):return False
            return validate_answer(a,n,c) is True
        neo=broker.neo_factory()
        try:
            return complete_recovered_core_task(neo,store=store,attempt=attempt,terminal=terminal,
                     token=token,projection=projection,validate_answer=validate_current,
                     verify_slot_reconciled=verifier)
        finally:neo.close()
    return recover
