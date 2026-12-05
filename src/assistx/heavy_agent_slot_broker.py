"""Host-local candidate for exclusive, physically pinned specialist slots.

The resource owner must provision the ledger, authenticate the profile and
mediate every upstream request through this broker. Do not mix with the
legacy runtime-wide broker. Upstream must route to the exact physical slot,
enforce the absolute deadline and independently attest terminal identity.
"""
import fcntl
import hashlib
import json
import os
import re
import stat
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Event, Thread
from uuid import uuid4

from .fleet_resource_slot_ledger import SlotLeaseDenied
from .heavy_agent_capacity import select_profiles
from .heavy_agent_drain import check_drain
from .heavy_agent_graph_witness import issue_broker_refusal_certificate
from .heavy_agent_supervisor import BrokerAttempt, BrokerPreDispatchReceipt, Completion
from .lfm3_admitted_runner import AdmissionUnavailable
from .lfm3_sensorgraph_evidence import canonical

_HEARTBEAT = 5.0
_LEASE_MS = 25000

@dataclass(frozen=True)
class Terminal:
    call_id: str
    runtime_id: str
    generation: int
    slot: int
    epoch: int
    model: str
    content: str
    prompt_tokens: int
    completion_tokens: int
    finish_reason: str
    terminal: bool
    reasoning_present: bool
    reasoning_isolated: bool = False
    reasoning_tokens: int = 0

class HeavySlotBroker:
    def __init__(self,ledger,directory,profile,target,authorize,upstream,*,resource_guard=None,
                 refusal_signer=None,refusal_broker_id=None,refusal_epoch=None,
                 refusal_validity_ms=30_000,clock_ms=None,effect_lease_factory=None,
                 pre_dispatch_check=None,lease_identity=None):
        self.ledger=ledger
        self.root=Path(directory)
        self.profile=profile
        self.target=target
        self.authorize=authorize
        self.upstream=upstream
        self.resource_guard=resource_guard
        self.refusal_signer=refusal_signer
        self.refusal_broker_id=refusal_broker_id
        self.refusal_epoch=refusal_epoch
        self.refusal_validity_ms=refusal_validity_ms
        self.clock_ms=clock_ms or (lambda:int(time.time()*1000))
        self.effect_lease_factory=effect_lease_factory
        self.pre_dispatch_check=pre_dispatch_check
        self.lease_identity=lease_identity
        effect_mode=effect_lease_factory is not None
        if (effect_mode != (callable(pre_dispatch_check) and callable(lease_identity))
                or not effect_mode and (pre_dispatch_check is not None or lease_identity is not None)):
            raise AdmissionUnavailable("incomplete mobile physical effect integration")
        if effect_mode and not callable(effect_lease_factory):
            raise AdmissionUnavailable("invalid mobile physical effect factory")
        if refusal_signer is not None and (
                not callable(getattr(refusal_signer,"sign",None))
                or not isinstance(refusal_broker_id,str) or not refusal_broker_id
                or type(refusal_epoch) is not int or refusal_epoch<1
                or type(refusal_validity_ms) is not int
                or not 1_000<=refusal_validity_ms<=900_000):
            raise AdmissionUnavailable("invalid broker refusal signing configuration")
        if refusal_signer is None and (refusal_broker_id is not None or refusal_epoch is not None):
            raise AdmissionUnavailable("incomplete broker refusal signing configuration")
        self.prefix=hashlib.sha256(ledger.runtime_id.encode()).hexdigest()
        if (not callable(resource_guard) or not self.root.is_absolute() or profile.model!=target.provider_model
            or profile.measured_slots!=ledger.capacity
            or not select_profiles([profile],prompt_tokens=1,output_tokens=1,
                parallel_jobs=ledger.capacity,vram_bytes=profile.measured_peak_vram_bytes+1,
                reserve_bytes=1)):
            raise AdmissionUnavailable("unqualified heavy-slot profile")

    def _current(self):
        t=self.target
        if (t.pin.runtime_instance_id!=self.ledger.runtime_id
            or t.generation!=self.ledger.generation
            or t.expires_at_ms<=int(time.time()*1000)
            or self.authorize(t,self.profile) is not True):
            raise AdmissionUnavailable("heavy-slot authorization unavailable")

    def _resources(self):
        # No new dispatch under failed telemetry. Do not cancel an already
        # running call or clear its ambiguity fence due to host pressure.
        if self.resource_guard(self.target,self.profile) is not True:
            raise AdmissionUnavailable("resource preflight unavailable")

    def _effect_owner_guard(self, deadline):
        # The mobile effect lease owns the only renewal loop. Compose the
        # heavy broker's runtime authorization, deadline and resource admission.
        if time.monotonic() >= deadline:
            raise AdmissionUnavailable("dispatch deadline expired")
        self._current()
        self._resources()
        return True

    @contextmanager
    def _directory(self):
        fd=os.open(self.root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        try:
            st=os.fstat(fd)
            if st.st_uid!=os.geteuid() or st.st_mode&0o077:
                raise AdmissionUnavailable("invalid slot custody")
            yield fd
        finally:os.close(fd)

    def _lock(self,fd,name,nonblocking=False):
        lock=os.open(name,os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW|os.O_NONBLOCK,0o600,dir_fd=fd)
        try:
            st=os.fstat(lock)
            if not stat.S_ISREG(st.st_mode) or st.st_uid!=os.geteuid() or st.st_mode&0o077 or st.st_nlink!=1:
                raise AdmissionUnavailable("invalid lock custody")
            fcntl.flock(lock,fcntl.LOCK_EX|(fcntl.LOCK_NB if nonblocking else 0))
            return lock
        except BaseException:
            os.close(lock)
            raise

    @contextmanager
    def _gate(self,fd):
        lock=self._lock(fd,self.prefix+".gate")
        try:yield
        finally:os.close(lock)

    def _names(self,slot):
        stem=self.prefix+".slot-"+str(slot)
        return stem+".lock",stem+".inflight"

    def _check_orphans(self,fd):
        # Existing legacy marker is an explicit incompatible custody signal.
        if self.prefix+".inflight" in os.listdir(fd):
            raise AdmissionUnavailable("legacy runtime fence")
        for name in os.listdir(fd):
            if not name.startswith(self.prefix+".slot-") or not name.endswith(".inflight"):
                continue
            slot_name=name[:-len(".inflight")]+".lock"
            try:
                lock=self._lock(fd,slot_name,nonblocking=True)
            except BlockingIOError:
                continue  # another live coordinator currently owns this slot
            else:
                os.close(lock)
                raise AdmissionUnavailable("unresolved physical slot")

    def _signed_pre_dispatch_receipt(self,profile,planned,error):
        if self.refusal_signer is None or not isinstance(planned,BrokerAttempt):
            return None
        try:
            certificate=issue_broker_refusal_certificate(
                self.refusal_signer,broker_id=self.refusal_broker_id,
                broker_epoch=self.refusal_epoch,attempt_id=planned.attempt_id,
                request_sha256=planned.request_sha256,plan_sha256=planned.plan_sha256,
                task_id=planned.work.task_id,profile_id=profile.profile_id,
                reason=type(error).__name__,issued_at_ms=self.clock_ms(),
                validity_ms=self.refusal_validity_ms)
            body=certificate["body"]
            return BrokerPreDispatchReceipt(
                task_id=planned.work.task_id,profile_id=profile.profile_id,
                model_artifact_fingerprint=self.target.pin.artifact_fingerprint,
                runtime_instance_id=self.target.pin.runtime_instance_id,
                generation=self.target.generation,receipt_id=body["certificate_id"],
                reason=body["reason"],attempt_id=planned.attempt_id,
                request_sha256=planned.request_sha256,plan_sha256=planned.plan_sha256,
                refusal_certificate=certificate)
        except Exception:
            # A signing failure is not proof of refusal; callers must HOLD.
            return None

    def __call__(self,profile,planned,deadline):
        w=planned.work
        if (profile!=self.profile or type(planned.prompt_tokens) is not int
            or planned.prompt_tokens<1 or type(w.output_tokens) is not int
            or not 256<=w.output_tokens<=32768
            or planned.prompt_tokens+w.output_tokens+1024>profile.measured_context_per_slot
            or not isinstance(w.prompt,str) or not w.prompt.strip()
            or len(w.prompt.encode())>8*1024*1024
            or time.monotonic()>=deadline
            or isinstance(planned,BrokerAttempt) and (
                not re.fullmatch(r"[0-9a-f]{32}",planned.attempt_id)
                or not re.fullmatch(r"[0-9a-f]{64}",planned.request_sha256)
                or not re.fullmatch(r"[0-9a-f]{64}",planned.plan_sha256)
                or not re.fullmatch(r"[0-9a-f]{64}",planned.prompt_sha256)
                or not re.fullmatch(r"[0-9a-f]{64}",planned.token_sequence_sha256)
                or hashlib.sha256(w.prompt.encode()).hexdigest()!=planned.prompt_sha256
                or hashlib.sha256(canonical({
                    "task_id":w.task_id,"plan_sha256":planned.plan_sha256,
                    "profile_id":profile.profile_id,"model":profile.model,
                    "model_artifact_fingerprint":self.target.pin.artifact_fingerprint,
                    "runtime_instance_id":self.target.pin.runtime_instance_id,
                    "runtime_generation":self.target.generation,
                    "prompt_sha256":planned.prompt_sha256,
                    "token_sequence_sha256":planned.token_sequence_sha256,
                    "prompt_tokens":planned.prompt_tokens,
                    "output_tokens":w.output_tokens})).hexdigest()!=planned.request_sha256)):
            raise AdmissionUnavailable("invalid specialist work")
        try:
            self._current()
        except Exception as exc:
            receipt=self._signed_pre_dispatch_receipt(profile,planned,exc)
            if receipt is not None:
                exc.pre_dispatch_receipt=receipt
            raise
        call=uuid4().hex
        with self._directory() as fd:
            lock=None
            marker=None
            lease=None
            physical_effect=None
            dispatched=False
            released=False
            stop=Event()
            heartbeat=None
            failed=Event()
            try:
                with self._gate(fd):
                    self._current()
                    check_drain(fd,self.prefix)
                    self._check_orphans(fd)
                    self._resources()
                    try:
                        if self.effect_lease_factory is None:
                            lease=self.ledger.acquire("heavy-"+call,"claim-"+call,
                                duration_ms=_LEASE_MS,allow_expired_reclaim=False)
                        else:
                            lease_task_id,lease_claim_id=self.lease_identity(profile,planned,call)
                            lease=self.ledger.acquire(lease_task_id,lease_claim_id,
                                duration_ms=_LEASE_MS,allow_expired_reclaim=False)
                    except SlotLeaseDenied as exc:
                        raise AdmissionUnavailable("no safely reusable worker slot") from exc
                    if self.effect_lease_factory is None:
                        lock_name,marker_name=self._names(lease.slot)
                        lock=self._lock(fd,lock_name,nonblocking=True)
                        mark=os.open(marker_name,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=fd)
                        marker=marker_name
                        with os.fdopen(mark,"w") as f:
                            json.dump({"call_id":call,"generation":lease.generation,
                                       "slot":lease.slot,"epoch":lease.epoch},f)
                            f.flush();os.fsync(f.fileno())
                        os.fsync(fd)
                    else:
                        physical_effect=self.effect_lease_factory(lease,call,profile,planned)
                        if (physical_effect.lease!=lease or physical_effect.ledger is not self.ledger
                                or Path(physical_effect.root).resolve(strict=True)!=self.root.resolve(strict=True)
                                or physical_effect.target.runtime_id!=self.target.pin.runtime_instance_id
                                or physical_effect.target.runtime_generation!=self.target.generation
                                or physical_effect.target.artifact_fingerprint!=self.target.pin.artifact_fingerprint
                                or not all(callable(getattr(physical_effect,name,None)) for name in
                                    ("begin_effect","finish_terminal","check_lock","close","add_owner_guard"))):
                            raise AdmissionUnavailable("mobile physical effect owner mismatch")
                        physical_effect.add_owner_guard(lambda: self._effect_owner_guard(deadline))
                if physical_effect is None:
                    self.ledger.validate_effect(lease)
                    self._current()
                    self._resources()
                    if time.monotonic()>=deadline:
                        raise AdmissionUnavailable("dispatch deadline exhausted")
                    def renew():
                        nonlocal lease
                        while not stop.wait(_HEARTBEAT):
                            try:
                                self._current()
                                self._resources()
                                if time.monotonic()>=deadline:raise TimeoutError
                                lease=self.ledger.renew(lease,duration_ms=_LEASE_MS)
                            except Exception:
                                failed.set()
                                return
                    heartbeat=Thread(target=renew,daemon=True)
                    heartbeat.start()
                    dispatched=True
                else:
                    lease=physical_effect.lease
                    self.ledger.validate_effect(lease)
                    self._current()
                    self._resources()
                    if time.monotonic()>=deadline:
                        raise AdmissionUnavailable("dispatch deadline exhausted")
                    if self.pre_dispatch_check(profile,planned,physical_effect,deadline) is not True:
                        raise AdmissionUnavailable("mobile dispatch admission unavailable")
                    # From this point a failure is ambiguous even if the transport
                    # call itself has not yet been entered.
                    dispatched=True
                    physical_effect.begin_effect()
                    lease=physical_effect.lease

                result=self.upstream(self.target,call,lease.slot,lease.epoch,planned,deadline)
                if physical_effect is None:
                    stop.set()
                    if heartbeat is not None:heartbeat.join()
                    if failed.is_set() or time.monotonic()>=deadline:
                        raise AdmissionUnavailable("lease or deadline lost")
                else:
                    lease=physical_effect.lease
                    if (time.monotonic()>=deadline
                            or physical_effect.check_lock(
                                lease,physical_effect.target,physical_effect.identity) is not True):
                        raise AdmissionUnavailable("mobile physical lease or deadline lost")
                if (not isinstance(result,Terminal) or result.terminal is not True
                    or (result.call_id,result.runtime_id,result.generation,result.slot,result.epoch,result.model)
                    !=(call,lease.runtime_id,lease.generation,lease.slot,lease.epoch,profile.model)):
                    raise AdmissionUnavailable("unattested terminal slot identity")
                self._current()
                lease=physical_effect.lease if physical_effect is not None else lease
                self.ledger.validate_effect(lease)
                if physical_effect is None:
                    self.ledger.release(lease)
                    released=True
                # A separated channel is acceptable ONLY for a separately
                # qualified, owner-authorized isolated profile. The upstream
                # adapter must attest separation; no reasoning text is accepted.
                if (type(result.reasoning_present) is not bool
                    or type(result.reasoning_isolated) is not bool
                    or type(result.reasoning_tokens) is not int
                    or type(result.completion_tokens) is not int
                    or type(result.prompt_tokens) is not int
                    or result.prompt_tokens!=planned.prompt_tokens
                    or not 0<result.completion_tokens<=w.output_tokens
                    or not 0<=result.reasoning_tokens<result.completion_tokens
                    or result.finish_reason!="stop"
                    or not isinstance(result.content,str) or not result.content.strip()
                    or len(result.content.encode("utf-8"))>1024*1024
                    or re.search(r"<\s*/?\s*(think|analysis|reasoning)\b",result.content,re.I)):
                    raise AdmissionUnavailable("invalid terminal output or reasoning envelope")
                if result.reasoning_present:
                    if (profile.reasoning_mode!="isolated" or result.reasoning_isolated is not True
                        or result.reasoning_tokens<=0):
                        raise AdmissionUnavailable("reasoning envelope rejected")
                elif result.reasoning_isolated or result.reasoning_tokens!=0:
                    raise AdmissionUnavailable("inconsistent reasoning metadata")
                # Bind the receipt to the exact prompt, final answer, usage and
                # qualified profile; no raw prompt/answer/hidden reasoning in it.
                receipt=hashlib.sha256(json.dumps({
                    "call":call,"runtime":lease.runtime_id,"generation":lease.generation,
                    "slot":lease.slot,"epoch":lease.epoch,"profile":profile.profile_id,
                    "artifact":self.target.pin.artifact_fingerprint,"task":w.task_id,
                    "prompt_sha256":hashlib.sha256(w.prompt.encode()).hexdigest(),
                    "answer_sha256":hashlib.sha256(result.content.encode()).hexdigest(),
                    "prompt_tokens":result.prompt_tokens,"completion_tokens":result.completion_tokens,
                    "reasoning_mode":profile.reasoning_mode,"reasoning_tokens":result.reasoning_tokens,
                    "output_budget":w.output_tokens
                },sort_keys=True,separators=(",",":")).encode()).hexdigest()
                completion=Completion(w.task_id,profile.profile_id,profile.model,result.content,
                    result.prompt_tokens,result.completion_tokens,True,result.finish_reason,
                    receipt,result.reasoning_tokens)
                if physical_effect is not None:
                    physical_effect.finish_terminal(result,completion)
                    released=physical_effect.release_confirmed
                return completion
            except Exception as exc:
                # Only a failure before the effect-intent boundary can receive
                # a typed pre-dispatch refusal. The effect owner fences all later
                # uncertainty, including failed begin_effect calls.
                if not dispatched:
                    receipt=self._signed_pre_dispatch_receipt(profile,planned,exc)
                    if receipt is None and self.refusal_signer is None:
                        try:
                            receipt=BrokerPreDispatchReceipt(
                                task_id=w.task_id,profile_id=profile.profile_id,
                                model_artifact_fingerprint=self.target.pin.artifact_fingerprint,
                                runtime_instance_id=self.target.pin.runtime_instance_id,
                                generation=self.target.generation,
                                receipt_id="broker-pre-dispatch-"+call,
                                reason=type(exc).__name__)
                        except Exception:
                            receipt=None
                    if receipt is not None:
                        try:exc.pre_dispatch_receipt=receipt
                        except Exception:pass
                raise
            finally:
                stop.set()
                if heartbeat is not None:heartbeat.join()
                try:
                    with self._gate(fd):
                        if physical_effect is not None:
                            try:
                                physical_effect.close()
                            except Exception:
                                pass
                        else:
                            if lease is not None and not dispatched and not released:
                                try:
                                    self.ledger.release(lease)
                                    released=True
                                except Exception:pass
                            if marker is not None and (lease is None or released):
                                os.unlink(marker,dir_fd=fd);os.fsync(fd)
                            if lock is not None:os.close(lock);lock=None
                finally:
                    if lock is not None:os.close(lock)
