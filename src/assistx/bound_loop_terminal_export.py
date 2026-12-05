"""Owner-side signed loop terminal export, separate from execution admission.

The trusted owner must independently bind the consumed reservation to the
physical effect BEFORE dispatch, persist the exact provider response bytes,
and verify the witnessed checkpoint against that binding. A normalized heavy
agent completion is not interchangeable with the raw provider response.
This module never provisions keys, dispatches a model, or releases a slot.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re
import time

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from .inference_attempt_ledger import DispatchBinding
from .mobile_broker_admission import MobileSlotBinding, MobileTarget
from .mobile_physical_execution import MobileTerminalObservation, MobileTerminalPersistenceReceipt

DOMAIN=b"assistx-bound-loop-terminal.v1\x00"
SHA=re.compile(r"[0-9a-f]{64}\Z")
LABEL=re.compile(r"[A-Za-z0-9_.:-]{1,256}\Z")


class TerminalExportHold(RuntimeError):
    pass


def canonical(document):
    return json.dumps(document,sort_keys=True,separators=(",",":"),ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


@dataclass(frozen=True)
class SignedTerminalExport:
    document: bytes
    signature: bytes


class OwnerTerminalExporter:
    def __init__(self, *, authority_id, authority_generation, runtime_id,
                 runtime_generation, owner_key, verify_exact_checkpoint, clock_ms=None):
        if (not isinstance(authority_id,str) or not LABEL.fullmatch(authority_id)
                or not isinstance(runtime_id,str) or not LABEL.fullmatch(runtime_id)
                or any(type(n) is not int or n<1 for n in
                       (authority_generation,runtime_generation))
                or not isinstance(owner_key,Ed25519PrivateKey)
                or not callable(verify_exact_checkpoint)):
            raise TerminalExportHold("owner export authority unavailable")
        self.authority_id=authority_id
        self.authority_generation=authority_generation
        self.runtime_id=runtime_id
        self.runtime_generation=runtime_generation
        self._key=owner_key
        self._verify=verify_exact_checkpoint
        self._clock=clock_ms or (lambda:int(time.time()*1000))

    def export(self, *, dispatch: DispatchBinding, request_id, attempt,
               consumed: dict, request_bytes: bytes, response_bytes: bytes,
               observation: MobileTerminalObservation,
               receipt: MobileTerminalPersistenceReceipt) -> SignedTerminalExport:
        """Sign only when the independent checkpoint covers the exact binding.

        verify_exact_checkpoint receives (canonical document bytes, receipt,
        observation, request bytes, response bytes). It MUST verify the
        independently persisted pre-dispatch reservation/slot mapping and
        terminal response, not simply the generic mobile receipt signature.
        """
        try:
            if (not isinstance(dispatch,DispatchBinding)
                    or not isinstance(request_id,str) or not re.fullmatch(r"loop:[0-9a-f]{64}",request_id)
                    or type(attempt) is not int or not 1<=attempt<=100000
                    or not isinstance(consumed,dict)
                    or set(consumed)!={"request_id","attempt","binding_sha256","status","dispatch_authorized"}
                    or consumed["request_id"]!=request_id or type(consumed["attempt"]) is not int
                    or consumed["attempt"]!=attempt or consumed["binding_sha256"]!=dispatch.digest
                    or consumed["status"]!="consumed" or consumed["dispatch_authorized"] is not False
                    or type(request_bytes) is not bytes or not 0<len(request_bytes)<=4*1024*1024
                    or hashlib.sha256(request_bytes).hexdigest()!=dispatch.payload_sha256
                    or type(response_bytes) is not bytes or not 0<len(response_bytes)<=2*1024*1024
                    or not isinstance(observation,MobileTerminalObservation)
                    or not isinstance(receipt,MobileTerminalPersistenceReceipt)
                    or dispatch.route!="chat_completions" or dispatch.runtime_id!=self.runtime_id
                    or observation.runtime_id!=self.runtime_id
                    or type(observation.runtime_generation) is not int
                    or observation.runtime_generation!=self.runtime_generation
                    or observation.artifact_fingerprint!="sha256:"+dispatch.artifact_sha256
                    or observation.terminal is not True or observation.finish_reason!="stop"
                    or observation.response_sha256!=hashlib.sha256(response_bytes).hexdigest()
                    or receipt.execution_id!=observation.execution_id
                    or receipt.response_sha256!=observation.response_sha256
                    or receipt.durable is not True):
                raise ValueError()
            target=MobileTarget(self.runtime_id,self.runtime_generation,observation.artifact_fingerprint)
            target.validate()
            target_sha=hashlib.sha256(canonical({"runtime_id":target.runtime_id,
                "runtime_generation":target.runtime_generation,"artifact_fingerprint":target.artifact_fingerprint})).hexdigest()
            binding=MobileSlotBinding(self.runtime_id,self.runtime_generation,observation.slot,
                                      observation.epoch,observation.lease_token_sha256)
            if receipt.target_sha256!=target_sha or receipt.slot_binding_sha256!=binding.sha256:
                raise ValueError()
            if (not isinstance(observation.execution_id,str)
                    or not re.fullmatch(r"[0-9a-f]{32}",observation.execution_id)
                    or not isinstance(receipt.journal_id,str)
                    or not re.fullmatch(r"[0-9a-f]{32}",receipt.journal_id)
                    or not isinstance(receipt.signature,str)
                    or not re.fullmatch(r"[0-9a-f]{128}",receipt.signature)
                    or type(receipt.witness_generation) is not int or receipt.witness_generation<1
                    or not isinstance(receipt.witness_root_sha256,str)
                    or not SHA.fullmatch(receipt.witness_root_sha256)):
                raise ValueError()
            now=self._clock()
            if (type(now) is not int or type(receipt.persisted_at_ms) is not int
                    or not 0<receipt.persisted_at_ms<=now
                    or now-receipt.persisted_at_ms>30000):
                raise ValueError()
            doc=dict(schema="assistx-bound-loop-terminal.v1",authority_id=self.authority_id,
                authority_generation=self.authority_generation,runtime_id=self.runtime_id,
                runtime_generation=self.runtime_generation,provider_model=dispatch.provider_model,
                artifact_sha256=dispatch.artifact_sha256,request_id=request_id,attempt=attempt,
                binding_sha256=dispatch.digest,response_sha256=observation.response_sha256,
                execution_id=observation.execution_id,slot=observation.slot,epoch=observation.epoch,
                lease_token_sha256=observation.lease_token_sha256,
                witness_generation=receipt.witness_generation,witness_root_sha256=receipt.witness_root_sha256,
                persisted_at_ms=receipt.persisted_at_ms,issued_at_ms=now,expires_at_ms=now+10000)
            raw=canonical(doc)
            if len(raw)>4096 or self._verify(raw,receipt,observation,request_bytes,response_bytes) is not True:
                raise ValueError()
            after=self._clock()
            if type(after) is not int or not now<=after<=now+2000:
                raise ValueError()
            return SignedTerminalExport(raw,self._key.sign(DOMAIN+raw))
        except Exception:
            raise TerminalExportHold("exact witnessed terminal unavailable") from None
