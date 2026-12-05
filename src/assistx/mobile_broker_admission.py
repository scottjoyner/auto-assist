"""Separate mobile broker admission contract; no production dispatch route.

The broker consumes separately authorized phase permits through its existing
DispatchPermitLedger. The owner/request reservation stays stable across
claim reissuance; the immutable plan digest binds the exact wire and target.
Only the broker process may access its ledger. This is not a runtime slot
scheduler, authority service, or rollback-resistant deployment.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from .executor_security import ExecutorTokenCodec
from .mobile_request_digest import mobile_request_digest
from .owner_identity import canonical_identity

_DOMAIN = b"assistx-mobile-owner-permit-v1\0"
_HEX = re.compile(r"[0-9a-f]{32}\Z")
_SHA = re.compile(r"[0-9a-f]{64}\Z")
_LABEL = re.compile(r"[A-Za-z0-9_.:-]{1,160}\Z")


class MobileAdmissionDenied(ValueError):
    pass


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


def digest(domain, value):
    return hashlib.sha256(domain + b"\0" + canonical(value)).hexdigest()


@dataclass(frozen=True)
class MobileTarget:
    runtime_id: str
    runtime_generation: int
    artifact_fingerprint: str

    def validate(self):
        if (not isinstance(self.runtime_id, str) or not _LABEL.fullmatch(self.runtime_id)
                or type(self.runtime_generation) is not int or self.runtime_generation < 1
                or not isinstance(self.artifact_fingerprint, str) or not 1 <= len(self.artifact_fingerprint) <= 256):
            raise MobileAdmissionDenied("invalid mobile target")


@dataclass(frozen=True)
class MobileAdmissionIdentity:
    reservation_sha256: str
    plan_sha256: str
    principal_sha256: str
    claim_sha256: str


def identity_from_claim(*, token: str, verifier: ExecutorTokenCodec, payload: dict,
                        target: MobileTarget, now_ms: int) -> MobileAdmissionIdentity:
    """Verify the original signed claim and exact wire; no authority granted."""
    try:
        target.validate()
        if type(now_ms) is not int or now_ms < 1 or not isinstance(verifier, ExecutorTokenCodec):
            raise ValueError()
        claims = verifier.decode(token, audience="auto-router", now=now_ms//1000)
        owner = canonical_identity(claims)
        wire = mobile_request_digest(payload)
        meta = payload["metadata"]
        scope = {"model_handle":meta["assistx_mobile_model_handle"],
                 "artifact_fingerprint":meta["assistx_artifact_fingerprint"], "request_sha256":wire}
        if (claims.get("mobile_artifact_scope") != scope or payload["stream"] is not False
                or target.artifact_fingerprint != scope["artifact_fingerprint"]
                or claims.get("allowed_model_aliases") != ["auto/local"]
                or claims.get("allowed_tools") != [] or claims.get("allowed_paths") != []
                or claims.get("repository") != "" or claims.get("scopes") != ["heartbeat","complete","inference"]
                or type(claims.get("max_attempts")) is not int or claims["max_attempts"] != 1
                or type(claims.get("max_output_tokens")) is not int or payload["max_tokens"] > claims["max_output_tokens"]
                or type(claims.get("projection_generation")) is not int or claims["projection_generation"] < 1
                or any(type(claims.get(k)) is not str or not _LABEL.fullmatch(claims[k]) for k in ("task_id","claim_id","agent_id"))):
            raise ValueError()
        principal = digest(b"assistx-mobile-principal-v1", owner)
        # Deliberately excludes claim/JTI, wire and target: none may mint another
        # spend for the same immutable owner/request identity. Task and active claim
        # are bound separately in the plan.
        reservation = digest(b"assistx-mobile-reservation-v1", [principal,meta["assistx_mobile_request_id"]])
        plan = digest(b"assistx-mobile-plan-v1", [reservation,claims["task_id"],claims["claim_id"],claims["agent_id"],wire,target.runtime_id,target.runtime_generation,target.artifact_fingerprint,claims["projection_generation"]])
        claim = digest(b"assistx-mobile-claim-v1", [claims["task_id"],claims["claim_id"],claims["agent_id"],claims["jti"],claims["exp"]])
        return MobileAdmissionIdentity(reservation,plan,principal,claim)
    except Exception:
        raise MobileAdmissionDenied("mobile claim or target unavailable") from None


@dataclass(frozen=True)
class MobilePermit:
    payload_json: str
    signature: str


@dataclass(frozen=True)
class MobileSlotBinding:
    runtime_id: str
    runtime_generation: int
    slot: int
    epoch: int
    lease_token_sha256: str

    def document(self):
        if (type(self.runtime_id) is not str or not _LABEL.fullmatch(self.runtime_id)
                or type(self.runtime_generation) is not int or self.runtime_generation < 1
                or type(self.slot) is not int or not 0 <= self.slot < 16
                or type(self.epoch) is not int or not 1 <= self.epoch < 2**63
                or type(self.lease_token_sha256) is not str or not _SHA.fullmatch(self.lease_token_sha256)):
            raise MobileAdmissionDenied("invalid physical slot binding")
        return {"runtime_id": self.runtime_id, "runtime_generation": self.runtime_generation,
                "slot": self.slot, "epoch": self.epoch, "lease_token_sha256": self.lease_token_sha256}

    @property
    def sha256(self):
        return digest(b"assistx-mobile-physical-slot-v1", self.document())


def permit_payload(*, identity: MobileAdmissionIdentity, attempt_id: str, phase: str,
                   authority_id: str, authority_generation: int, broker_id: str,
                   broker_generation: int, permit_id: str, issued_at_ms: int, expires_at_ms: int,
                   slot_binding: MobileSlotBinding | None = None, version: int = 1):
    if (phase not in ("preflight","dispatch")
            or any(type(x) is not str or not _HEX.fullmatch(x) for x in (attempt_id,permit_id))
            or any(type(x) is not str or not _SHA.fullmatch(x) for x in (identity.reservation_sha256,identity.plan_sha256,identity.principal_sha256,identity.claim_sha256))
            or any(type(x) is not str or not _LABEL.fullmatch(x) for x in (authority_id,broker_id))
            or any(type(x) is not int or x < 1 for x in (authority_generation,broker_generation,issued_at_ms,expires_at_ms))
            or not 0 < expires_at_ms-issued_at_ms <= 15000):
        raise MobileAdmissionDenied("invalid mobile permit")
    if (type(version) is not int or version not in (1, 2)
            or (version == 1 and slot_binding is not None)
            or (version == 2 and ((phase == "dispatch") != isinstance(slot_binding, MobileSlotBinding)))
            or (phase == "preflight" and slot_binding is not None)):
        raise MobileAdmissionDenied("invalid slot permit version")
    doc = {"schema":f"mobile-owner-permit.v{version}", "reservation_sha256":identity.reservation_sha256,
            "plan_sha256":identity.plan_sha256,"principal_sha256":identity.principal_sha256,"claim_sha256":identity.claim_sha256,
            "attempt_id":attempt_id,"phase":phase,"authority_id":authority_id,"authority_generation":authority_generation,
            "broker_id":broker_id,"broker_generation":broker_generation,"permit_id":permit_id,"issued_at_ms":issued_at_ms,"expires_at_ms":expires_at_ms}
    if version == 2:
        doc["slot_binding"] = slot_binding.document() if slot_binding is not None else None
    return doc


class MobileBrokerAdmission:
    """Local adapter over the existing broker ledger, not a new ledger.

    `live_check` is a trusted broker-side admission/claim/slot check, not a
    request parameter or default-allow callback. A real implementation and
    independent owner signer remain mandatory for deployment.
    """
    def __init__(self, *, ledger, claim_verifier, owner_public_key, authority_id,
                 authority_generation, broker_id, broker_generation, live_check, clock_ms=None,
                 physical_slot_check=None):
        if not isinstance(owner_public_key, Ed25519PublicKey) or not callable(live_check):
            raise MobileAdmissionDenied("independent admission unavailable")
        if not isinstance(claim_verifier, ExecutorTokenCodec) or claim_verifier.public_key is None:
            raise MobileAdmissionDenied("claim verifier unavailable")
        from cryptography.hazmat.primitives import serialization
        raw=lambda k:k.public_bytes(serialization.Encoding.Raw,serialization.PublicFormat.Raw)
        if raw(owner_public_key)==raw(claim_verifier.public_key):
            raise MobileAdmissionDenied("owner and claim signing keys must differ")
        self.ledger=ledger;self.verifier=claim_verifier;self.owner_key=owner_public_key
        self.authority_id=authority_id;self.authority_generation=authority_generation
        self.broker_id=broker_id;self.broker_generation=broker_generation
        if physical_slot_check is not None and not callable(physical_slot_check):
            raise MobileAdmissionDenied("physical slot checker unavailable")
        self.physical_slot_check = physical_slot_check
        self.live_check=live_check;self.clock_ms=clock_ms or (lambda:int(time.time()*1000))

    def consume(self, *, token, payload, target, attempt_id, permit, phase, slot_binding=None):
        try:
            now=self.clock_ms()
            ident=identity_from_claim(token=token,verifier=self.verifier,payload=payload,target=target,now_ms=now)
            if not isinstance(permit,MobilePermit) or not re.fullmatch(r"[0-9a-f]{128}",permit.signature) or len(permit.payload_json)>4096:
                raise ValueError()
            doc=json.loads(permit.payload_json)
            version = 2 if self.physical_slot_check is not None else 1
            if slot_binding is not None and (not isinstance(slot_binding, MobileSlotBinding)
                    or slot_binding.runtime_id != target.runtime_id
                    or slot_binding.runtime_generation != target.runtime_generation):
                raise ValueError()
            expected=permit_payload(identity=ident,attempt_id=attempt_id,phase=phase,authority_id=self.authority_id,
                authority_generation=self.authority_generation,broker_id=self.broker_id,broker_generation=self.broker_generation,
                permit_id=doc["permit_id"],issued_at_ms=doc["issued_at_ms"],expires_at_ms=doc["expires_at_ms"],
                version=version,slot_binding=slot_binding)
            raw=canonical(expected)
            if raw.decode()!=permit.payload_json or not doc["issued_at_ms"]<=now<doc["expires_at_ms"]:
                raise ValueError()
            self.owner_key.verify(bytes.fromhex(permit.signature),_DOMAIN+raw)
            if self.live_check(token,ident,target,phase) is not True:
                raise ValueError()
            if version == 2 and phase == "dispatch" and self.physical_slot_check(token, ident, target, slot_binding) is not True:
                raise ValueError()
            # Recheck time after independent live admission, before spending.
            now=self.clock_ms()
            if not doc["issued_at_ms"]<=now<doc["expires_at_ms"] or identity_from_claim(token=token,verifier=self.verifier,payload=payload,target=target,now_ms=now)!=ident:
                raise ValueError()
            if phase=="preflight":
                reserve = self.ledger.reserve_slot_bound if version == 2 else self.ledger.reserve
                reserve(attempt_id=attempt_id,request_sha256=ident.reservation_sha256,
                    plan_sha256=ident.plan_sha256,preflight_permit_id=doc["permit_id"],now_ms=now)
            elif phase=="dispatch" and version == 2:
                self.ledger.mark_dispatch_slot_bound(attempt_id=attempt_id,request_sha256=ident.reservation_sha256,
                    plan_sha256=ident.plan_sha256,dispatch_permit_id=doc["permit_id"],now_ms=now,
                    slot_binding_sha256=slot_binding.sha256)
            elif phase=="dispatch":
                self.ledger.mark_dispatch_bound(attempt_id=attempt_id,request_sha256=ident.reservation_sha256,
                    plan_sha256=ident.plan_sha256,dispatch_permit_id=doc["permit_id"],now_ms=now)
            else:raise ValueError()
            # After a durable spend, loss of live authority is a HOLD, never a
            # refund. The executor must still hold its physical effect lock.
            if version == 2:
                if self.live_check(token,ident,target,phase) is not True:
                    raise ValueError()
                if phase == "dispatch" and self.physical_slot_check(token,ident,target,slot_binding) is not True:
                    raise ValueError()
            # Both legacy and slot-bound permits must remain valid after durable
            # acknowledgement and any post-spend live checks. Never refund a
            # committed spend on stale or ambiguous acknowledgement.
            after = self.clock_ms()
            if (not now <= after < doc["expires_at_ms"]
                    or identity_from_claim(token=token,verifier=self.verifier,payload=payload,target=target,now_ms=after)!=ident):
                raise ValueError()
            return ident
        except Exception:
            raise MobileAdmissionDenied("mobile broker admission denied") from None


class MobileLiveAdmissionCheck:
    """Broker-local claim check plus independently controlled slot admission.

    The injected slot checker must validate the selected runtime's actual
    artifact/process/lease and generation. It is deliberately mandatory and
    must not be supplied by a request or inferred from catalog visibility.
    """
    def __init__(self, *, verifier, neo_factory, slot_check, clock_ms=None):
        if not isinstance(verifier, ExecutorTokenCodec) or verifier.public_key is None or not callable(neo_factory) or not callable(slot_check):
            raise MobileAdmissionDenied("live admission unavailable")
        self.verifier = verifier
        self.neo_factory = neo_factory
        self.slot_check = slot_check
        self.clock_ms = clock_ms or (lambda: int(time.time()*1000))

    def __call__(self, token, identity, target, phase):
        from .executor_claims import read_claim_state, assert_claim_matches
        from .owner_identity import owner_required
        try:
            if not owner_required() or phase not in ("preflight", "dispatch"):
                return False
            start = self.clock_ms()
            claims = self.verifier.decode(token, audience="auto-router", now=start//1000)
            def current_claim_is_valid():
                state = read_claim_state(self.neo_factory, claims["task_id"])
                now = self.clock_ms()
                assert_claim_matches(claims, state)
                return (
                    owner_required()
                    and state.get("active") is True
                    and state.get("status") in ("CLAIMED", "RUNNING")
                    and state.get("kind") == "mobile_model_inference_v1"
                    and state.get("mobile_wire_sha256") == claims["mobile_artifact_scope"]["request_sha256"]
                    and canonical_identity(state) == canonical_identity(claims)
                    and identity.principal_sha256 == digest(b"assistx-mobile-principal-v1", canonical_identity(claims))
                    and state["projection_expires_at_ts"] > now
                    and state["lease_expires_at_ts"] > now
                    and now < claims["exp"] * 1000 <= state["projection_expires_at_ts"]
                    and type(state["checked_at_ms"]) is int
                    and 0 <= now-state["checked_at_ms"] <= 2000
                    and 0 <= now-start <= 2000
                    and target.artifact_fingerprint == claims["mobile_artifact_scope"]["artifact_fingerprint"]
                )

            if not current_claim_is_valid():
                return False
            if self.slot_check(target, claims["projection_generation"], identity, phase) is not True:
                return False
            # Slot validation may block while the authoritative task is revoked
            # or reassigned. Read again before reporting admission. This is a
            # bounded recheck, not an atomic cross-service spend transaction.
            if not 0 <= self.clock_ms() - start <= 2000:
                return False
            return current_claim_is_valid()
        except Exception:
            return False
