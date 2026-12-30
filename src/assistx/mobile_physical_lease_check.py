"""Bridge mobile v2 permits to the existing host-local physical slot ledger.

The lease supplier and effect-lock check must be broker-owned, never derived
from incoming HTTP fields. This validates a live lease; it does not acquire a
slot, attest GPU execution, establish independent signer custody, or hold the
physical effect lock on behalf of the caller.
"""
from __future__ import annotations

import hashlib
import re
import time

from .executor_security import ExecutorTokenCodec
from .fleet_resource_slot_ledger import FencedSlotLedger, SlotLease
from .mobile_broker_admission import (
    MobileAdmissionDenied, MobileAdmissionIdentity, MobileSlotBinding,
    MobileTarget, digest,
)
from .owner_identity import canonical_identity, owner_required


def binding_from_lease(lease: SlotLease) -> MobileSlotBinding:
    if (not isinstance(lease, SlotLease) or type(lease.token) is not str
            or re.fullmatch(r"[0-9a-f]{64}", lease.token) is None):
        raise MobileAdmissionDenied("invalid physical lease")
    binding = MobileSlotBinding(
        lease.runtime_id, lease.generation, lease.slot, lease.epoch,
        hashlib.sha256(lease.token.encode("ascii")).hexdigest(),
    )
    binding.document()
    return binding


class MobilePhysicalLeaseCheck:
    """Trusted in-process checker for MobileBrokerAdmission.physical_slot_check.

    The broker must keep the effect lock throughout admission and invocation.
    The supplier returns the currently held lease (including any renewal),
    and the independent custody callback checks the actual effect-lock ownership
    and runtime artifact. Neither callback may be supplied by the request.
    """

    def __init__(self, *, ledger, verifier, lease_supplier, effect_lock_check):
        if (not isinstance(ledger, FencedSlotLedger)
                or not isinstance(verifier, ExecutorTokenCodec)
                or verifier.public_key is None
                or not callable(lease_supplier) or not callable(effect_lock_check)):
            raise MobileAdmissionDenied("physical lease validation unavailable")
        self._ledger = ledger
        self._verifier = verifier
        self._lease_supplier = lease_supplier
        self._effect_lock_check = effect_lock_check

    def __call__(self, token, identity, target, binding):
        try:
            start = int(time.time()*1000)
            if (not owner_required() or not isinstance(identity, MobileAdmissionIdentity)
                    or not isinstance(target, MobileTarget)
                    or not isinstance(binding, MobileSlotBinding)):
                return False
            target.validate()
            claims = self._verifier.decode(token, audience="auto-router", now=start//1000)
            owner = canonical_identity(claims)
            if (type(claims.get("max_attempts")) is not int or claims["max_attempts"] != 1
                    or identity.principal_sha256 != digest(b"assistx-mobile-principal-v1", owner)
                    or identity.claim_sha256 != digest(b"assistx-mobile-claim-v1", [
                        claims["task_id"], claims["claim_id"], claims["agent_id"],
                        claims["jti"], claims["exp"]])
                    or claims.get("mobile_artifact_scope", {}).get("artifact_fingerprint") != target.artifact_fingerprint
                    or target.runtime_id != self._ledger.runtime_id
                    or target.runtime_generation != self._ledger.generation):
                return False
            lease = self._lease_supplier()
            if (not isinstance(lease, SlotLease)
                    or lease.task_id != claims["task_id"] or lease.claim_id != claims["claim_id"]
                    or binding_from_lease(lease) != binding):
                return False
            self._ledger.validate_effect(lease)
            if self._effect_lock_check(lease, target, identity) is not True:
                return False
            # Reject a lease that changes while the custody check is running.
            # A later invocation may validate a renewed lease with the same
            # epoch/token, but a single check must observe one current lease.
            if self._lease_supplier() != lease:
                return False
            self._ledger.validate_effect(lease)
            now = int(time.time()*1000)
            return (0 <= now-start <= 2000 and now < lease.expires_at_ms
                    and now < claims["exp"]*1000)
        except Exception:
            return False
