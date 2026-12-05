"""Two-stage exact-byte checkpoint for a single owner-provisioned loop attempt.

No runtime transport, key provisioning, automatic recovery or dispatch authority.
Each instance uses a dedicated private directory and independently registered
WitnessBinding. Partial writes and ambiguous witness advances remain HOLD.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from .bound_loop_terminal_export import canonical
from .heavy_agent_graph_witness import WitnessBinding
from .inference_attempt_ledger import DispatchBinding
from .mobile_broker_admission import MobileSlotBinding, MobileTarget
from .mobile_physical_execution import MobileTerminalObservation, MobileTerminalPersistenceReceipt

SHA=re.compile(r"[0-9a-f]{64}\Z")
ID=re.compile(r"[0-9a-f]{32}\Z")
MAX_RESPONSE=2*1024*1024


class ExactCheckpointHold(RuntimeError):
    pass


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


class ExactLoopCheckpoint:
    """One reservation, one physical effect, one witnessed terminal.

    Caller owns the pre-dispatch slot/effect lock and must validate consumption
    independently. The witness scope is registered out of band with
    identity_sha256; this object cannot register or replace a scope.
    """
    def __init__(self, directory, *, witness, dispatch, request_id, attempt,
                 target, binding, execution_id, clock_ms=None):
        if (not isinstance(witness,WitnessBinding)
                or not isinstance(dispatch,DispatchBinding)
                or not isinstance(target,MobileTarget)
                or not isinstance(binding,MobileSlotBinding)
                or not isinstance(request_id,str) or not re.fullmatch(r"loop:[0-9a-f]{64}",request_id)
                or type(attempt) is not int or not 1<=attempt<=100000
                or not isinstance(execution_id,str) or not ID.fullmatch(execution_id)):
            raise ExactCheckpointHold("checkpoint identity unavailable")
        target.validate()
        if (dispatch.route!="chat_completions" or dispatch.runtime_id!=target.runtime_id
                or target.artifact_fingerprint!="sha256:"+dispatch.artifact_sha256
                or binding.runtime_id!=target.runtime_id or binding.runtime_generation!=target.runtime_generation):
            raise ExactCheckpointHold("checkpoint target mismatch")
        self.root=Path(directory)
        self.witness=witness
        self.target=target
        self.binding=binding
        self.dispatch=dispatch
        self.clock=clock_ms or (lambda:int(time.time()*1000))
        self.identity=dict(schema="assistx-exact-loop-checkpoint.v1",
            request_id=request_id,attempt=attempt,execution_id=execution_id,
            runtime_id=target.runtime_id,runtime_generation=target.runtime_generation,
            provider_model=dispatch.provider_model,artifact_sha256=dispatch.artifact_sha256,
            binding_sha256=dispatch.digest,request_sha256=dispatch.payload_sha256,
            slot=binding.slot,epoch=binding.epoch,lease_token_sha256=binding.lease_token_sha256,
            witness_scope=witness.identity())
        self.identity_sha256=sha(canonical(self.identity))
        self.target_sha256=sha(canonical(dict(runtime_id=target.runtime_id,
            runtime_generation=target.runtime_generation,artifact_fingerprint=target.artifact_fingerprint)))

    @contextmanager
    def _locked(self):
        fd=lock=None
        try:
            if not self.root.is_absolute() or self.root.resolve(strict=True)!=self.root:
                raise ValueError()
            fd=os.open(self.root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
            st=os.fstat(fd)
            if st.st_uid!=os.geteuid() or st.st_mode&0o077:
                raise ValueError()
            lock=os.open("checkpoint.lock",os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW|os.O_NONBLOCK,0o600,dir_fd=fd)
            self._file_stat(lock)
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            yield fd
        except Exception:
            raise ExactCheckpointHold("exact checkpoint unavailable") from None
        finally:
            if lock is not None:os.close(lock)
            if fd is not None:os.close(fd)

    @staticmethod
    def _file_stat(fd):
        st=os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid!=os.geteuid() or st.st_mode&0o077 or st.st_nlink!=1:
            raise ValueError()
        return st

    def _put(self,fd,name,raw):
        out=os.open(name,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=fd)
        with os.fdopen(out,"wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.fsync(fd)

    def _get(self,fd,name,maximum):
        x=os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=fd)
        with os.fdopen(x,"rb") as stream:
            st=self._file_stat(stream.fileno())
            if not 0<st.st_size<=maximum:raise ValueError()
            raw=stream.read(maximum+1)
            if len(raw)!=st.st_size:raise ValueError()
            return raw

    def _intent(self):
        return canonical(dict(identity=self.identity,state="effect_intent"))

    def _head(self,sequence,raw):
        return dict(sequence=sequence,checksum=sha(raw))

    def begin(self,request_bytes,*,verify_consumed_and_slot):
        """Call before provider transport. Never retries an existing intent."""
        with self._locked() as fd:
            if (type(request_bytes) is not bytes or not 0<len(request_bytes)<=4*1024*1024
                    or sha(request_bytes)!=self.dispatch.payload_sha256
                    or not callable(verify_consumed_and_slot)
                    or self.witness.read(self.identity_sha256) is not None
                    or verify_consumed_and_slot(canonical(self.identity)) is not True):
                raise ValueError()
            raw=self._intent()
            self._put(fd,"intent.json",raw)
            self.witness.advance(self.identity_sha256,None,self._head(1,raw))
            if self.witness.read(self.identity_sha256)!=self._head(1,raw):
                raise ValueError()

    def _terminal_doc(self,observation,response,now,journal_id):
        if (not isinstance(observation,MobileTerminalObservation)
                or observation.execution_id!=self.identity["execution_id"]
                or observation.runtime_id!=self.target.runtime_id
                or type(observation.runtime_generation) is not int
                or observation.runtime_generation!=self.target.runtime_generation
                or observation.artifact_fingerprint!=self.target.artifact_fingerprint
                or type(observation.slot) is not int or observation.slot!=self.binding.slot
                or type(observation.epoch) is not int or observation.epoch!=self.binding.epoch
                or observation.lease_token_sha256!=self.binding.lease_token_sha256
                or observation.finish_reason!="stop" or observation.terminal is not True
                or type(response) is not bytes or not 0<len(response)<=MAX_RESPONSE
                or observation.response_sha256!=sha(response)
                or type(now) is not int or now<=0 or not ID.fullmatch(journal_id)):
            raise ValueError()
        return dict(identity_sha256=self.identity_sha256,previous_sha256=sha(self._intent()),
                    state="terminal",response_sha256=sha(response),response_size=len(response),
                    persisted_at_ms=now,journal_id=journal_id)

    def persist(self,execution_id,target,identity,binding,observation,response):
        """MobilePhysicalEffectLease.persist_terminal adapter, exact response bytes."""
        with self._locked() as fd:
            intent=self._intent()
            if (execution_id!=self.identity["execution_id"] or target!=self.target or binding!=self.binding
                    or self._get(fd,"intent.json",8192)!=intent
                    or self.witness.read(self.identity_sha256)!=self._head(1,intent)):
                raise ValueError()
            doc=self._terminal_doc(observation,response,self.clock(),uuid4().hex)
            raw=canonical(doc)
            self._put(fd,"response.bin",response)
            self._put(fd,"terminal.json",raw)
            head=self._head(2,raw)
            self.witness.advance(self.identity_sha256,self._head(1,intent),head)
            body,signature=self.witness.read_attestation(self.identity_sha256)
            if body["head"]!=head:raise ValueError()
            return MobileTerminalPersistenceReceipt(journal_id=doc["journal_id"],
                execution_id=execution_id,target_sha256=self.target_sha256,
                slot_binding_sha256=binding.sha256,response_sha256=doc["response_sha256"],
                persisted_at_ms=doc["persisted_at_ms"],witness_generation=2,
                witness_root_sha256=head["checksum"],signature=signature.hex(),durable=True,witness_body=body)

    def _verify(self,fd,receipt,observation,response=None):
        stored=self._get(fd,"response.bin",MAX_RESPONSE)
        if response is not None and stored!=response:return False
        if self._get(fd,"intent.json",8192)!=self._intent():return False
        raw=self._get(fd,"terminal.json",8192)
        if (not isinstance(receipt,MobileTerminalPersistenceReceipt)
                or receipt.durable is not True or receipt.execution_id!=self.identity["execution_id"]
                or receipt.target_sha256!=self.target_sha256 or receipt.slot_binding_sha256!=self.binding.sha256
                or receipt.response_sha256!=sha(stored) or receipt.witness_generation!=2
                or receipt.witness_root_sha256!=sha(raw)
                or raw!=canonical(self._terminal_doc(observation,stored,receipt.persisted_at_ms,receipt.journal_id))):
            return False
        body=receipt.witness_body
        if (not isinstance(body,dict) or set(body)!={"schema","scope","identity_sha256","challenge","head"}
                or body["schema"]!="graph-checkpoint-witness.v1" or body["scope"]!=self.witness.identity()
                or body["identity_sha256"]!=self.identity_sha256 or not SHA.fullmatch(body["challenge"])
                or body["head"]!=self._head(2,raw)):
            return False
        Ed25519PublicKey.from_public_bytes(self.witness.public_key).verify(bytes.fromhex(receipt.signature),canonical(body))
        return self.witness.read(self.identity_sha256)==self._head(2,raw)

    def verify_terminal(self,receipt,observation):
        try:
            with self._locked() as fd:return self._verify(fd,receipt,observation)
        except Exception:return False

    def verify_exact_checkpoint(self,raw,receipt,observation,request,response):
        """OwnerTerminalExporter adapter: validate signed export against stored identity."""
        try:
            doc=json.loads(raw)
            if (canonical(doc)!=raw or sha(request)!=self.dispatch.payload_sha256
                    or any(doc[k]!=self.identity[k] for k in ("request_id","attempt","execution_id",
                         "runtime_id","runtime_generation","provider_model","artifact_sha256",
                         "binding_sha256","slot","epoch","lease_token_sha256"))
                    or doc["response_sha256"]!=sha(response)
                    or doc["witness_generation"]!=receipt.witness_generation
                    or doc["witness_root_sha256"]!=receipt.witness_root_sha256
                    or doc["persisted_at_ms"]!=receipt.persisted_at_ms):
                return False
            with self._locked() as fd:return self._verify(fd,receipt,observation,response)
        except Exception:return False


    def recover_terminal_metadata(self):
        """Read a complete, independently witnessed terminal without replay.

        Return metadata only; never publish response content or release a slot.
        The pinned checkpoint identity must come from independently maintained
        owner inventory, not from an untrusted directory or receipt.
        A generation-one intent or an ambiguous witness advance stays HOLD.
        """
        with self._locked() as fd:
            if self._get(fd,"intent.json",8192)!=self._intent():
                raise ValueError()
            raw=self._get(fd,"terminal.json",8192)
            doc=json.loads(raw)
            if not isinstance(doc,dict) or set(doc)!={"identity_sha256","previous_sha256",
                    "state","response_sha256","response_size","persisted_at_ms","journal_id"}:
                raise ValueError()
            stored=self._get(fd,"response.bin",MAX_RESPONSE)
            observation=MobileTerminalObservation(
                execution_id=self.identity["execution_id"],
                runtime_id=self.target.runtime_id,
                runtime_generation=self.target.runtime_generation,
                artifact_fingerprint=self.target.artifact_fingerprint,
                slot=self.binding.slot,epoch=self.binding.epoch,
                lease_token_sha256=self.binding.lease_token_sha256,
                response_sha256=sha(stored),finish_reason="stop",terminal=True)
            expected=self._terminal_doc(observation,stored,doc["persisted_at_ms"],doc["journal_id"])
            if raw!=canonical(expected):
                raise ValueError()
            body,signature=self.witness.read_attestation(self.identity_sha256)
            head=self._head(2,raw)
            if body["head"]!=head:
                raise ValueError()
            # read_attestation verifies a fresh challenge, scope and signature.
            # The bytes must remain identical throughout the locked read.
            if (self._get(fd,"terminal.json",8192)!=raw
                    or self._get(fd,"response.bin",MAX_RESPONSE)!=stored
                    or self._get(fd,"intent.json",8192)!=self._intent()):
                raise ValueError()
            return dict(identity_sha256=self.identity_sha256,
                request_id=self.identity["request_id"],attempt=self.identity["attempt"],
                binding_sha256=self.dispatch.digest,execution_id=self.identity["execution_id"],
                runtime_id=self.target.runtime_id,runtime_generation=self.target.runtime_generation,
                slot=self.binding.slot,epoch=self.binding.epoch,
                lease_token_sha256=self.binding.lease_token_sha256,
                response_sha256=expected["response_sha256"],
                persisted_at_ms=expected["persisted_at_ms"],
                witness_generation=2,witness_root_sha256=head["checksum"])
