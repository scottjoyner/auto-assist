"""Candidate multi-slot broker with explicit memory and slot admission.

Persistent per-slot markers survive crashes, while advisory locks serialize
marker changes. An uncertain upstream result quarantines only its slot. A
shared runtime mode lock excludes the legacy single-call broker, and the
maintenance drain gates all new heavy dispatches.
"""
import fcntl
import hashlib
import json
import os
import stat
import threading
import time
import uuid

from .lfm3_fenced_broker import FencedBroker, TerminalResult
from .lfm3_admitted_runner import AdmissionUnavailable, BrokerResult
from .lfm3_agent_canary import ToolUnavailable
from .fleet_resource_slot_ledger import SlotLeaseDenied
from .heavy_agent_drain import runtime_gate, check_drain


class HeavyFencedBroker(FencedBroker):
    def __init__(self, ledger, marker_dir, authorize, upstream, *, context_tokens,
                 tokenize, memory_ready, slot_ready, allow_thinking=False,
                 renew_seconds=5):
        super().__init__(ledger, marker_dir, authorize, upstream)
        if (type(context_tokens) is not int or not 4096 <= context_tokens <= 1048576
                or not 0 < renew_seconds <= 10 or not callable(memory_ready)
                or not callable(slot_ready)):
            raise ValueError("invalid profile or missing resource admission callbacks")
        self.context_tokens = context_tokens
        self.tokenize = tokenize
        self.memory_ready = memory_ready
        self.slot_ready = slot_ready
        self.allow_thinking = allow_thinking
        self.renew_seconds = renew_seconds

    def _memory(self):
        try:
            if self.memory_ready() is True:
                return
        except Exception:
            pass
        raise AdmissionUnavailable("inference memory admission unavailable")

    def _slot(self, target, slot):
        try:
            return self.slot_ready(target, slot) is True
        except Exception:
            return False

    def available_slots(self, target):
        """Conservative capacity snapshot; no reservation is made here."""
        fd = None
        modefd = None
        try:
            self._current(target)
            self._memory()
            fd = self._directory_fd()
            modefd = self._mode_lock(fd, shared=True)
            with runtime_gate(fd, self.prefix):
                check_drain(fd, self.prefix)
                try:
                    os.stat(self.name, dir_fd=fd, follow_symlinks=False)
                    return ()  # legacy runtime-wide invocation owns this runtime
                except FileNotFoundError:
                    pass
                free = []
                # Expired-but-occupied ledger rows are intentionally excluded.
                for slot in self.ledger.free_slots():
                    if not self._slot(target, slot):
                        continue
                    stem = self.prefix + ".slot-" + str(slot)
                    try:
                        os.stat(stem + ".inflight", dir_fd=fd, follow_symlinks=False)
                        continue
                    except FileNotFoundError:
                        pass
                    lockfd = os.open(stem + ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
                                     0o600, dir_fd=fd)
                    try:
                        info = os.fstat(lockfd)
                        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                                or info.st_mode & 0o077 or info.st_nlink != 1):
                            return ()
                        try:
                            fcntl.flock(lockfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            free.append(slot)
                        except BlockingIOError:
                            continue
                    finally:
                        os.close(lockfd)
                return tuple(free)
        except Exception:
            return ()
        finally:
            if modefd is not None:
                os.close(modefd)
            if fd is not None:
                os.close(fd)

    def ready(self, target):
        return bool(self.available_slots(target))

    def __call__(self, target, body, seconds=120):
        self._current(target)
        self._memory()
        if (not isinstance(body, dict)
                or set(body) != {"model", "messages", "stream", "temperature", "max_tokens",
                                 "chat_template_kwargs", "response_format"}
                or body["model"] != target.provider_model or body["stream"] is not False
                or type(body["max_tokens"]) is not int or not 1 <= body["max_tokens"] <= 16384
                or not 0 < seconds <= 300
                or not isinstance(body["chat_template_kwargs"], dict)
                or type(body["chat_template_kwargs"].get("enable_thinking")) is not bool
                or body["chat_template_kwargs"] not in ({"enable_thinking": False}, {"enable_thinking": True})
                or (body["chat_template_kwargs"]["enable_thinking"] and not self.allow_thinking)):
            raise ToolUnavailable("invalid_response")
        tokens = self.tokenize(body)
        if type(tokens) is not int or not 0 < tokens <= self.context_tokens - body["max_tokens"]:
            raise ToolUnavailable("invalid_response")

        fd = self._directory_fd()
        modefd = None
        lockfd = None
        marker = None
        lease = None
        started = False
        released = False
        call_id = uuid.uuid4().hex
        stop = threading.Event()
        fault = threading.Event()
        thread = None
        deadline = time.monotonic() + seconds
        try:
            modefd = self._mode_lock(fd, shared=True)
            with runtime_gate(fd, self.prefix):
                check_drain(fd, self.prefix)
                try:
                    os.stat(self.name, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    raise AdmissionUnavailable("legacy runtime unresolved")

                for slot in self.ledger.free_slots():
                    if not self._slot(target, slot):
                        continue
                    stem = self.prefix + ".slot-" + str(slot)
                    candidate = os.open(stem + ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
                                        0o600, dir_fd=fd)
                    info = os.fstat(candidate)
                    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                            or info.st_mode & 0o077 or info.st_nlink != 1):
                        os.close(candidate)
                        raise AdmissionUnavailable("invalid heavy slot lock custody")
                    try:
                        fcntl.flock(candidate, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        os.close(candidate)
                        continue
                    try:
                        mark = os.open(stem + ".inflight",
                                       os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                                       0o600, dir_fd=fd)
                    except FileExistsError:
                        os.close(candidate)
                        continue
                    lockfd = candidate
                    marker = stem + ".inflight"
                    with os.fdopen(mark, "w") as handle:
                        json.dump({"call_id": call_id, "generation": target.generation,
                                   "slot": slot}, handle)
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.fsync(fd)
                    try:
                        lease = self.ledger.acquire(
                            "heavy-" + call_id, "claim-" + call_id,
                            slot_index=slot, allow_expired_reclaim=False,
                        )
                    except SlotLeaseDenied:
                        os.unlink(marker, dir_fd=fd)
                        os.fsync(fd)
                        marker = None
                        os.close(lockfd)
                        lockfd = None
                        continue
                    break

            if lease is None:
                raise AdmissionUnavailable("no safely reusable worker slot")
            self._current(target)
            self._memory()
            if not self._slot(target, lease.slot):
                raise AdmissionUnavailable("physical slot admission changed")
            self.ledger.validate_effect(lease)

            def heartbeat():
                nonlocal lease
                while not stop.wait(self.renew_seconds):
                    try:
                        self._current(target)
                        self._memory()
                        if not self._slot(target, lease.slot):
                            raise AdmissionUnavailable("physical slot admission changed")
                        if time.monotonic() >= deadline:
                            raise TimeoutError()
                        lease = self.ledger.renew(lease)
                    except Exception:
                        fault.set()
                        return

            remaining = min(seconds, (target.expires_at_ms - int(time.time() * 1000)) / 1000 - 1)
            if remaining <= 0:
                raise AdmissionUnavailable("insufficient admission lifetime")
            thread = threading.Thread(target=heartbeat, daemon=True)
            thread.start()
            started = True
            # The owner-mediated upstream must bind the physical slot and attest termination.
            result = self.upstream(target, body, remaining, lease.slot)
            stop.set()
            thread.join()
            if (fault.is_set() or time.monotonic() > deadline
                    or not isinstance(result, TerminalResult) or result.target != target
                    or result.terminal is not True or type(result.physical_slot) is not int
                    or result.physical_slot != lease.slot):
                raise ToolUnavailable("incomplete")
            self._current(target)
            self._memory()
            if not self._slot(target, lease.slot):
                raise AdmissionUnavailable("physical slot admission changed")
            self.ledger.validate_effect(lease)
            self.ledger.release(lease)
            released = True
            receipt = hashlib.sha256(
                f"{call_id}:{lease.runtime_id}:{lease.generation}:{lease.slot}:{lease.epoch}".encode()
            ).hexdigest()
            return BrokerResult(target, result.content, result.finish_reason,
                                receipt, result.reasoning_present)
        finally:
            stop.set()
            if thread is not None:
                thread.join()
            try:
                with runtime_gate(fd, self.prefix):
                    if lease is not None and not started and not released:
                        self.ledger.release(lease)
                        released = True
                    if marker and released:
                        os.unlink(marker, dir_fd=fd)
                        os.fsync(fd)
            finally:
                if lockfd is not None:
                    os.close(lockfd)
                if modefd is not None:
                    os.close(modefd)
                os.close(fd)
