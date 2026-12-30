"""Core-model attempt consumption on the existing witnessed authority.

No schema creation, grant provisioning, witness signing or direct upstream
calls. A single independently administered authority must be used by all
broker replicas. A consumed or ambiguous round never retries automatically,
even under a new claim, token, model, projection generation or physical slot.
"""
import re
from cryptography.hazmat.primitives import serialization
from .core_physical_broker import CoreAttempt, digest
from .core_endpoint_harnesses import CORE_HARNESSES
from .inference_attempt_ledger import AttemptDenied, DispatchBinding
from .inference_attempt_recovery import RecoverableWitnessedAttemptLedger
from .mobile_broker_admission import MobileAdmissionIdentity, MobileSlotBinding
from .owner_identity import canonical_identity


class CoreWitnessedAttemptConsumer:
    def __init__(self, authority):
        if not isinstance(authority,RecoverableWitnessedAttemptLedger):
            raise AttemptDenied("recoverable_shared_authority_required")
        raw=lambda k:k.public_bytes(serialization.Encoding.Raw,serialization.PublicFormat.Raw)
        if (authority.verifier.public_key is None
                or raw(authority.verifier.public_key)==raw(authority._witness_key)):
            raise AttemptDenied("independent_witness_key_required")
        self.authority=authority

    def __call__(self,token,attempt,identity,binding):
        if (not isinstance(attempt,CoreAttempt)
                or not isinstance(identity,MobileAdmissionIdentity)
                or not isinstance(binding,MobileSlotBinding)):
            raise AttemptDenied("core_attempt_identity_invalid")
        claims=self.authority.verifier.decode(token,audience="auto-router")
        owner=canonical_identity(claims)
        policy=CORE_HARNESSES.get(attempt.alias)
        fields=("task_id","claim_id","agent_id","projection_generation")
        if (policy is None or attempt.provider_model!=policy.provider_model
                or attempt.resource_group!=policy.resource_group
                or any(claims.get(k)!=getattr(attempt,k) for k in fields)
                or type(attempt.round) is not int or not 1<=attempt.round<=policy.rounds
                or type(claims.get("max_attempts")) is not int
                or attempt.round>claims["max_attempts"]
                or type(attempt.input_tokens) is not int or not 1<=attempt.input_tokens<=policy.input_ceiling
                or type(attempt.output_tokens) is not int or not 1<=attempt.output_tokens<=policy.output_ceiling
                or binding.runtime_id!=attempt.runtime_id
                or not re.fullmatch(r"sha256:[0-9a-f]{64}",attempt.artifact_fingerprint)):
            raise AttemptDenied("core_attempt_binding_invalid")
        expected=MobileAdmissionIdentity(
            digest("core-reservation-v1",[owner,attempt.task_id]),
            digest("core-plan-v1",attempt.__dict__),
            digest("core-principal-v1",owner),
            digest("core-claim-v1",[claims[k] for k in ("task_id","claim_id","agent_id","jti","exp")]))
        expected_id=digest("core-attempt-v1",[owner,attempt.task_id,attempt.claim_id,
                          attempt.projection_generation,attempt.correlation_id,attempt.round])
        if expected!=identity or expected_id!=attempt.attempt_id:
            raise AttemptDenied("core_attempt_digest_invalid")
        # Task IDs are immutable under the owner namespace. A later claim may
        # not resurrect a previously spent round. No caller-controlled retry ID.
        stable_id="core-round:"+digest("core-round-v1",[owner,attempt.task_id,attempt.round])
        if attempt.stable_request_id!=stable_id:
            raise AttemptDenied("core_stable_request_mismatch")
        dispatch=DispatchBinding(attempt.runtime_id,attempt.provider_model,
                    attempt.artifact_fingerprint[7:],attempt.request_sha256,
                    "chat_completions",slot_binding_sha256=binding.sha256)
        args=dict(request_id=stable_id,model=attempt.alias,
                  input_tokens=attempt.input_tokens,output_tokens=attempt.output_tokens,
                  dispatch=dispatch)
        reserved=self.authority.reserve(token,**args)
        consumed=self.authority.consume_dispatch(token,**args)
        if type(reserved) is not int or reserved<1 or type(consumed) is not int or consumed!=reserved:
            raise AttemptDenied("core_spend_acknowledgement_invalid")
        return True
