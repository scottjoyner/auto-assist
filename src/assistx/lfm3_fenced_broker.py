"""Host-local broker candidate; requires independently provisioned owner grant.

No network transport, grant creation, or deployment wiring. The injected
upstream must be the exclusive owner-mediated inference path and attest
terminal execution. A durable marker blocks reuse after an ambiguous outcome.
This legacy broker serializes its runtime-wide calls and is mutually exclusive
with the shared-lock multi-slot heavy broker.
"""
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import time
from typing import Callable
import uuid

from .fleet_resource_slot_ledger import FencedSlotLedger, SlotLeaseDenied
from .lfm3_admitted_runner import AdmittedTarget, BrokerResult, AdmissionUnavailable
from .lfm3_agent_canary import ToolUnavailable
from .heavy_agent_drain import runtime_gate,check_drain,pending


@dataclass(frozen=True)
class TerminalResult:
    target: AdmittedTarget
    content: str
    finish_reason: str
    reasoning_present: bool
    terminal: bool
    physical_slot: int | None = None


class FencedBroker:
    def __init__(self, ledger: FencedSlotLedger, marker_dir: Path,
                 authorize: Callable, upstream: Callable):
        self.ledger = ledger
        self.directory = Path(marker_dir)
        self.authorize = authorize
        self.upstream = upstream
        self.prefix = hashlib.sha256(ledger.runtime_id.encode()).hexdigest()
        self.name = self.prefix + ".inflight"

    def _directory_fd(self):
        if not self.directory.is_absolute():
            raise AdmissionUnavailable("invalid broker custody")
        try:
            fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as exc:
            raise AdmissionUnavailable("broker custody unavailable") from exc
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            os.close(fd)
            raise AdmissionUnavailable("invalid broker custody")
        return fd

    def _mode_lock(self, fd, *, shared):
        """Cross-broker mode fence; heavy multi-slot calls share, legacy calls exclude."""
        lockfd = os.open(self.name + ".mode", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
                         0o600, dir_fd=fd)
        try:
            info = os.fstat(lockfd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o077 or info.st_nlink != 1):
                raise AdmissionUnavailable("invalid runtime mode-lock custody")
            operation = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
            fcntl.flock(lockfd, operation | fcntl.LOCK_NB)
            return lockfd
        except BlockingIOError as exc:
            os.close(lockfd)
            raise AdmissionUnavailable("incompatible runtime broker active") from exc
        except Exception:
            os.close(lockfd)
            raise

    def _current(self, target):
        if (target.pin.runtime_instance_id != self.ledger.runtime_id
            or target.generation != self.ledger.generation
            or target.expires_at_ms <= int(time.time()*1000)
            or self.authorize(target) is not True):
            raise AdmissionUnavailable("broker admission unavailable")

    def ready(self, target):
        try:
            self._current(target)
            fd = self._directory_fd()
            try:
                with runtime_gate(fd,self.prefix):
                    check_drain(fd,self.prefix)
                    return not pending(fd,self.prefix) and bool(self.ledger.free_slots())
            finally:
                os.close(fd)
        except Exception:
            return False

    def __call__(self, target, body):
        self._current(target)
        if (not isinstance(body, dict) or body.get("model") != target.provider_model
            or body.get("stream") is not False
            or body.get("chat_template_kwargs") != {"enable_thinking":False}
            or type(body.get("max_tokens")) is not int or not 1 <= body["max_tokens"] <= 256
            or set(body) != {"model","messages","stream","temperature","max_tokens",
                             "chat_template_kwargs","response_format"}):
            raise ToolUnavailable("invalid_response")
        fd = self._directory_fd()
        modefd = None
        created = False
        dispatch_started = False
        terminal_released = False
        call_id = uuid.uuid4().hex
        lease = None
        try:
            modefd = self._mode_lock(fd, shared=False)
            with runtime_gate(fd,self.prefix):
                check_drain(fd,self.prefix)
                if pending(fd,self.prefix):
                    raise AdmissionUnavailable("runtime busy or unresolved inference")
                mark = os.open(self.name, os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,
                               0o600, dir_fd=fd)
                created = True
                with os.fdopen(mark,"w") as f:
                    json.dump({"call_id":call_id,"generation":target.generation},f)
                    f.flush()
                    os.fsync(f.fileno())
                os.fsync(fd)
            self._current(target)
            try:
                lease = self.ledger.acquire("agent-"+call_id,"claim-"+call_id,
                    duration_ms=25000,allow_expired_reclaim=False)
            except SlotLeaseDenied as exc:
                raise AdmissionUnavailable("no safely reusable runtime slot") from exc
            self.ledger.validate_effect(lease)
            self._current(target)
            remaining = min(lease.expires_at_ms,target.expires_at_ms)-int(time.time()*1000)
            if remaining < 2000:
                raise AdmissionUnavailable("insufficient lease lifetime")
            # Once the transport starts, failures are ambiguous unless the
            # exclusive upstream returns an attested terminal result.
            dispatch_started = True
            result = self.upstream(target,body,min(20.0,(remaining-1000)/1000))
            if not isinstance(result,TerminalResult) or result.target != target or result.terminal is not True:
                raise ToolUnavailable("identity_mismatch")
            self._current(target)
            self.ledger.validate_effect(lease)
            self.ledger.release(lease)
            terminal_released = True
            receipt = hashlib.sha256(
                f"{call_id}:{lease.runtime_id}:{lease.generation}:{lease.slot}:{lease.epoch}".encode()
            ).hexdigest()
            return BrokerResult(target,result.content,result.finish_reason,receipt,result.reasoning_present)
        finally:
            try:
                with runtime_gate(fd,self.prefix):
                    if lease is not None and not dispatch_started and not terminal_released:
                        try:
                            self.ledger.release(lease)
                            terminal_released=True
                        except Exception:
                            pass
                    if created and (lease is None or terminal_released):
                        os.unlink(self.name,dir_fd=fd)
                        os.fsync(fd)
            finally:
                if modefd is not None:
                    os.close(modefd)
                os.close(fd)

class FencedBrokerSet:
    """Server-owned dispatch table; no route supplied by the model or phone."""
    def __init__(self, brokers):
        self._brokers = dict(brokers)
        if not self._brokers or any(key != broker.ledger.runtime_id
                                    for key,broker in self._brokers.items()):
            raise ValueError("invalid broker table")

    def ready(self, target):
        broker = self._brokers.get(target.pin.runtime_instance_id)
        return broker is not None and broker.ready(target)

    def __call__(self, target, body):
        broker = self._brokers.get(target.pin.runtime_instance_id)
        if broker is None:
            raise AdmissionUnavailable("no approved broker for runtime")
        return broker(target,body)
