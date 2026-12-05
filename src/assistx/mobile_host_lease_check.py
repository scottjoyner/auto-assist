"""Host-local exact lease check for v2 mobile admission.

The trusted coordinator supplies its currently held lease, never a client
value. This checks SQLite custody and claim identity, not a physical effect
lock. The independent owner must also attest exclusive runtime custody and
the held effect lock. No grant, acquisition, release or inference here.
"""
from __future__ import annotations

import hashlib
import re
import time

from .executor_security import ExecutorTokenCodec
from .fleet_resource_slot_ledger import FencedSlotLedger, SlotLease
from .mobile_broker_admission import (
    MobileAdmissionDenied, MobileAdmissionIdentity, MobileSlotBinding, MobileTarget, digest,
)
from .owner_identity import canonical_identity, owner_required


def slot_binding_from_lease(lease: SlotLease) -> MobileSlotBinding:
    if not isinstance(lease, SlotLease) or not isinstance(lease.token, str) or not re.fullmatch(
        r"[0-9a-f]{64}", lease.token
    ):
        raise MobileAdmissionDenied("invalid host slot lease")
    binding = MobileSlotBinding(lease.runtime_id, lease.generation, lease.slot, lease.epoch,
                                hashlib.sha256(lease.token.encode("ascii")).hexdigest())
    binding.document()
    return binding


class MobileHostLeaseCheck:
    """Combine live signed claim, exact host ledger and owner custody check."""

    def __init__(self, *, ledger, verifier, held_lease, owner_attest, clock_ms=None):
        if (not isinstance(ledger, FencedSlotLedger)
                or not isinstance(verifier, ExecutorTokenCodec) or verifier.public_key is None
                or not callable(held_lease) or not callable(owner_attest)):
            raise MobileAdmissionDenied("host lease checker unavailable")
        self.ledger = ledger
        self.verifier = verifier
        self.held_lease = held_lease
        self.owner_attest = owner_attest
        self.clock_ms = clock_ms or (lambda: int(time.time()*1000))

    def __call__(self, token, identity, target, binding):
        try:
            start = self.clock_ms()
            if (not owner_required() or not isinstance(identity, MobileAdmissionIdentity)
                    or not isinstance(target, MobileTarget) or not isinstance(binding, MobileSlotBinding)
                    or type(start) is not int or start <= 0):
                return False
            target.validate()
            binding.document()
            claims = self.verifier.decode(token, audience="auto-router", now=start//1000)
            scope = claims.get("mobile_artifact_scope")
            if (not isinstance(scope, dict) or scope.get("artifact_fingerprint") != target.artifact_fingerprint
                    or claims.get("max_attempts") != 1
                    or identity.principal_sha256 != digest(b"assistx-mobile-principal-v1", canonical_identity(claims))
                    or identity.claim_sha256 != digest(b"assistx-mobile-claim-v1",
                        [claims[k] for k in ("task_id","claim_id","agent_id","jti","exp")])
                    or (target.runtime_id, target.runtime_generation) != (self.ledger.runtime_id,self.ledger.generation)
                    or (binding.runtime_id,binding.runtime_generation) != (target.runtime_id,target.runtime_generation)):
                return False
            lease = self.held_lease()
            if (not isinstance(lease, SlotLease) or lease.task_id != claims["task_id"]
                    or lease.claim_id != claims["claim_id"]
                    or slot_binding_from_lease(lease) != binding):
                return False
            self.ledger.validate_effect(lease)
            if self.owner_attest(target, identity, binding, self.ledger.owner_receipt_sha256) is not True:
                return False
            # Check a renewed lease or lost custody again. Never accept a new
            # token/epoch just because the selected slot number is unchanged.
            current = self.held_lease()
            if (not isinstance(current, SlotLease) or current.task_id != lease.task_id
                    or current.claim_id != lease.claim_id or slot_binding_from_lease(current) != binding):
                return False
            self.ledger.validate_effect(current)
            now = self.clock_ms()
            return type(now) is int and 0 <= now-start <= 2000 and now < current.expires_at_ms and now < claims["exp"]*1000
        except Exception:
            return False
