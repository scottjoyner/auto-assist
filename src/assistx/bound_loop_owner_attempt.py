"""Compose a single pre-provisioned owner attempt; no HTTP route or runtime provisioning.

Only a trusted owner process may supply the consume client, exact tokenizer,
live claim reader, runtime custody check, native terminal transport and signer.
The caller must supply a pre-acquired slot and registered checkpoint scope.
An OpenAI HTTP completion alone is NOT a native terminal observation.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re
import time

from .bound_loop_terminal_export import OwnerTerminalExporter, SignedTerminalExport
from .exact_loop_checkpoint import ExactLoopCheckpoint
from .executor_security import ExecutorTokenCodec
from .fleet_resource_slot_ledger import FencedSlotLedger, SlotLease
from .inference_attempt_broker import _check_live
from .mobile_broker_admission import MobileAdmissionIdentity, digest
from .mobile_physical_execution import MobilePhysicalEffectLease, MobileTerminalObservation
from .mobile_physical_lease_check import binding_from_lease


class OwnerAttemptHold(RuntimeError):
    pass


@dataclass(frozen=True)
class NativeTerminal:
    observation: MobileTerminalObservation
    response_bytes: bytes


@dataclass(frozen=True)
class VerifiedOwnerAttempt:
    consumed: dict
    response_bytes: bytes
    attestation: SignedTerminalExport


def _unique(pairs):
    result={}
    for key,value in pairs:
        if key in result:raise ValueError()
        result[key]=value
    return result


def execute_owner_attempt(*, token, alias, reserved, request_bytes, deadline,
                          verifier, read_claim, count_tokens, consume,
                          ledger, lease, checkpoint, marker_directory,
                          owner_check, native_invoke, cancel_upstream,
                          authority_id, authority_generation, owner_key):
    """Execute exactly once; ambiguous post-intent failures retain custody.

    consume is the separately authorized V2 consumption client, not a
    caller-supplied receipt. native_invoke must establish terminal evidence
    from the actual exclusive runtime, honor cancellation/deadline, and
    never retry. Neither callback is exposed as an HTTP request field.
    """
    try:
        if (not isinstance(verifier,ExecutorTokenCodec)
                or not isinstance(ledger,FencedSlotLedger)
                or not isinstance(lease,SlotLease)
                or not isinstance(checkpoint,ExactLoopCheckpoint)
                or not all(callable(fn) for fn in (read_claim,count_tokens,consume,owner_check,native_invoke,cancel_upstream))
                or type(deadline) not in (int,float) or not time.monotonic()<deadline<=time.monotonic()+900
                or type(request_bytes) is not bytes or not 0<len(request_bytes)<=4*1024*1024
                or not isinstance(reserved,dict)
                or set(reserved)!={"request_id","attempt","binding_sha256","status","dispatch_authorized"}
                or reserved["status"]!="reserved" or reserved["dispatch_authorized"] is not False
                or type(reserved["attempt"]) is not int):
            raise ValueError()
        target=checkpoint.target
        dispatch=checkpoint.dispatch
        ident=checkpoint.identity
        if (binding_from_lease(lease)!=checkpoint.binding
                or ledger.runtime_id!=target.runtime_id or ledger.generation!=target.runtime_generation
                or reserved["request_id"]!=ident["request_id"] or reserved["attempt"]!=ident["attempt"]
                or reserved["binding_sha256"]!=dispatch.digest
                or hashlib.sha256(request_bytes).hexdigest()!=dispatch.payload_sha256):
            raise ValueError()
        claims=verifier.decode(token,audience="auto-router")
        if (claims!=verifier.decode(token,audience="assistx-executor")
                or "mobile_artifact_scope" in claims
                or "inference" not in claims.get("scopes",[])
                or alias not in claims.get("allowed_model_aliases",[])
                or lease.task_id!=claims.get("task_id") or lease.claim_id!=claims.get("claim_id")):
            raise ValueError()
        body=json.loads(request_bytes,object_pairs_hook=_unique)
        if (not isinstance(body,dict) or set(body)!={"model","messages","stream","temperature","max_tokens"}
                or body["model"]!=dispatch.provider_model or body["stream"] is not False
                or not isinstance(body["messages"],list) or len(body["messages"])!=2
                or any(not isinstance(m,dict) or set(m)!={"role","content"} or not isinstance(m["content"],str)
                       for m in body["messages"])
                or [m["role"] for m in body["messages"]]!=["system","user"]
                or type(body["temperature"]) not in (int,float) or not 0<=body["temperature"]<=2
                or type(body["max_tokens"]) is not int or not 1<=body["max_tokens"]<=claims["max_output_tokens"]):
            raise ValueError()
        def live():
            if time.monotonic()>=deadline:raise ValueError()
            current=verifier.decode(token,audience="auto-router")
            if current!=claims:raise ValueError()
            state=read_claim(claims["task_id"])
            _check_live(claims,state)
            if state.get("status") not in ("CLAIMED","RUNNING") or state.get("kind")=="mobile_model_inference_v1":
                raise ValueError()
        live()
        inputs=count_tokens(target,request_bytes)
        if type(inputs) is not int or not 1<=inputs<=claims["max_input_tokens"]:raise ValueError()
        # Separate domain from one-shot mobile permit identities. The generic
        # lease uses the same physical lock primitive, not mobile admission.
        identity=MobileAdmissionIdentity(
            digest(b"loop-owner-reservation-v1",[claims["task_id"],ident["request_id"]]),
            digest(b"loop-owner-plan-v1",[checkpoint.identity_sha256,claims["projection_generation"]]),
            digest(b"loop-owner-principal-v1",[claims["owner_issuer"],claims["owner_subject"]]),
            digest(b"loop-owner-claim-v1",[claims["task_id"],claims["claim_id"],claims["agent_id"],claims["jti"],claims["exp"]]))
        def custody(*args):
            try:
                live()
                return owner_check(*args) is True
            except Exception:return False
        exporter=OwnerTerminalExporter(authority_id=authority_id,authority_generation=authority_generation,
            runtime_id=target.runtime_id,runtime_generation=target.runtime_generation,owner_key=owner_key,
            verify_exact_checkpoint=checkpoint.verify_exact_checkpoint)
        with MobilePhysicalEffectLease(ledger=ledger,lease=lease,target=target,identity=identity,
                marker_directory=marker_directory,owner_check=custody,persist_terminal=checkpoint.persist,
                verify_terminal=checkpoint.verify_terminal,cancel_upstream=cancel_upstream,
                execution_id=ident["execution_id"]) as effect:
            consumed=consume(token,ident["request_id"],alias,inputs,body["max_tokens"],dispatch)
            expected={**reserved,"status":"consumed"}
            if (not isinstance(consumed,dict) or consumed!=expected
                    or type(consumed["attempt"]) is not int or consumed["dispatch_authorized"] is not False):
                raise ValueError()
            def consumed_and_slot(raw):
                live()
                return (raw==json.dumps(ident,sort_keys=True,separators=(",",":"),ensure_ascii=False,
                    allow_nan=False).encode() and effect.check_lock(effect.lease,target,identity))
            checkpoint.begin(request_bytes,verify_consumed_and_slot=consumed_and_slot)
            live()
            cancel=effect.begin_effect()
            live()
            if cancel.is_set() or not effect.check_lock(effect.lease,target,identity):raise ValueError()
            terminal=native_invoke(target,request_bytes,effect,deadline,cancel)
            if (not isinstance(terminal,NativeTerminal) or type(terminal.response_bytes) is not bytes
                    or not 0<len(terminal.response_bytes)<=2*1024*1024 or cancel.is_set()):
                raise ValueError()
            result=json.loads(terminal.response_bytes,object_pairs_hook=_unique)
            choices=result["choices"]
            if (result["model"]!=dispatch.provider_model or not isinstance(choices,list) or len(choices)!=1
                    or choices[0]["finish_reason"]!="stop" or choices[0]["message"]["role"]!="assistant"
                    or not isinstance(choices[0]["message"]["content"],str)
                    or any(choices[0]["message"].get(k) is not None for k in ("tool_calls","function_call"))):
                raise ValueError()
            live()
            receipt=effect.finish(terminal.observation,terminal.response_bytes)
            live()
            proof=exporter.export(dispatch=dispatch,request_id=ident["request_id"],attempt=ident["attempt"],
                consumed=consumed,request_bytes=request_bytes,response_bytes=terminal.response_bytes,
                observation=terminal.observation,receipt=receipt)
            live()
            return VerifiedOwnerAttempt(consumed,terminal.response_bytes,proof)
    except Exception:
        raise OwnerAttemptHold("owner attempt unavailable or outcome unconfirmed") from None
