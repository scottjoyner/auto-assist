"""Host-local candidate for exclusive, physically pinned specialist slots.

The resource owner must provision the ledger, authenticate the profile and
mediate every upstream request through this broker. Do not mix with the
legacy runtime-wide broker. Upstream must route to the exact physical slot,
enforce the absolute deadline and independently attest terminal identity.
"""
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from threading import Event, Thread
import time
from uuid import uuid4

from .heavy_agent_supervisor import Completion,BrokerPreDispatchReceipt
from .lfm3_admitted_runner import AdmissionUnavailable
from .heavy_agent_capacity import select_profiles
from .heavy_agent_drain import check_drain
from .fleet_resource_slot_ledger import SlotLeaseDenied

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
    def __init__(self,ledger,directory,profile,target,authorize,upstream,*,resource_guard=None):
        self.ledger=ledger
        self.root=Path(directory)
        self.profile=profile
        self.target=target
        self.authorize=authorize
        self.upstream=upstream
        self.resource_guard=resource_guard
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

    def __call__(self,profile,planned,deadline):
        w=planned.work
        if (profile!=self.profile or type(planned.prompt_tokens) is not int
            or planned.prompt_tokens<1 or type(w.output_tokens) is not int
            or not 256<=w.output_tokens<=32768
            or planned.prompt_tokens+w.output_tokens+1024>profile.measured_context_per_slot
            or not isinstance(w.prompt,str) or not w.prompt.strip()
            or len(w.prompt.encode())>8*1024*1024
            or time.monotonic()>=deadline):
            raise AdmissionUnavailable("invalid specialist work")
        self._current()
        call=uuid4().hex
        with self._directory() as fd:
            lock=None
            marker=None
            lease=None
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
                        lease=self.ledger.acquire("heavy-"+call,"claim-"+call,
                            duration_ms=_LEASE_MS,allow_expired_reclaim=False)
                    except SlotLeaseDenied as exc:
                        raise AdmissionUnavailable("no safely reusable worker slot") from exc
                    lock_name,marker_name=self._names(lease.slot)
                    lock=self._lock(fd,lock_name,nonblocking=True)
                    mark=os.open(marker_name,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=fd)
                    marker=marker_name
                    with os.fdopen(mark,"w") as f:
                        json.dump({"call_id":call,"generation":lease.generation,
                                   "slot":lease.slot,"epoch":lease.epoch},f)
                        f.flush();os.fsync(f.fileno())
                    os.fsync(fd)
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
                result=self.upstream(self.target,call,lease.slot,lease.epoch,planned,deadline)
                stop.set();heartbeat.join()
                if failed.is_set() or time.monotonic()>=deadline:
                    raise AdmissionUnavailable("lease or deadline lost")
                if (not isinstance(result,Terminal) or result.terminal is not True
                    or (result.call_id,result.runtime_id,result.generation,result.slot,result.epoch,result.model)
                    !=(call,lease.runtime_id,lease.generation,lease.slot,lease.epoch,profile.model)):
                    raise AdmissionUnavailable("unattested terminal slot identity")
                self._current()
                self.ledger.validate_effect(lease)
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
                return Completion(w.task_id,profile.profile_id,profile.model,result.content,
                                  result.prompt_tokens,result.completion_tokens,True,result.finish_reason,
                                  receipt,result.reasoning_tokens)
            except Exception as exc:
                # The flag changes immediately before the upstream call.
                # Only failures before that boundary receive a typed receipt.
                if not dispatched:
                    try:
                        exc.pre_dispatch_receipt=BrokerPreDispatchReceipt(
                            task_id=w.task_id,profile_id=profile.profile_id,
                            model_artifact_fingerprint=self.target.pin.artifact_fingerprint,
                            runtime_instance_id=self.target.pin.runtime_instance_id,
                            generation=self.target.generation,
                            receipt_id="broker-pre-dispatch-"+call,
                            reason=type(exc).__name__)
                    except Exception:
                        pass
                raise
            finally:
                stop.set()
                if heartbeat is not None:heartbeat.join()
                try:
                    with self._gate(fd):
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
