"""Exclusive host-local mobile effect lease with witnessed terminal persistence.

This is an opt-in execution primitive, not a production route. Compose it
with MobilePhysicalLeaseCheck by passing a supplier for lease and check_lock
as the effect_lock_check callback. Acquire it after the host slot lease and
before consuming the v2 dispatch permit.

The flock serializes live coordinators; the fsynced marker survives process
death and prevents automatic reuse after an ambiguous effect. A terminal
response must be persisted and independently verified before lease release.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from .fleet_resource_slot_ledger import FencedSlotLedger, MAX_LEASE_MS, SlotLease
from .mobile_broker_admission import MobileAdmissionIdentity, MobileTarget
from .mobile_physical_lease_check import binding_from_lease

_HEX32 = re.compile(r"[0-9a-f]{32}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_FINISH_REASON = re.compile(r"[A-Za-z0-9_.:-]{1,64}\Z")
_MAX_MARKER = 16 * 1024
_MAX_RESPONSE = 8 * 1024 * 1024


class MobileExecutionHold(RuntimeError):
    """The physical effect or its terminal custody cannot be safely released."""


def _canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")


def _write_all(fd: int, value: bytes) -> None:
    view = memoryview(value)
    while view:
        count = os.write(fd, view)
        if count <= 0:
            raise OSError("short marker write")
        view = view[count:]


@dataclass(frozen=True)
class MobileTerminalObservation:
    execution_id: str
    runtime_id: str
    runtime_generation: int
    artifact_fingerprint: str
    slot: int
    epoch: int
    lease_token_sha256: str
    response_sha256: str
    finish_reason: str
    terminal: bool


@dataclass(frozen=True)
class MobileTerminalPersistenceReceipt:
    journal_id: str
    execution_id: str
    target_sha256: str
    slot_binding_sha256: str
    response_sha256: str
    persisted_at_ms: int
    witness_generation: int
    witness_root_sha256: str
    signature: str
    durable: bool
    witness_body: dict | None = None


class MobilePhysicalEffectLease:
    """Own one physical slot from pre-dispatch through witnessed persistence.

    owner_check must independently attest the pinned runtime and exact owner
    custody. persist_terminal must durably store the response under execution_id
    idempotently. verify_terminal must independently verify the signed witness
    receipt. None has a default allow path.

    A failure after begin_effect leaves the occupied slot and marker in place.
    Cancellation is only a request; it never proves upstream quiescence.
    """

    def __init__(
        self,
        *,
        ledger: FencedSlotLedger,
        lease: SlotLease,
        target: MobileTarget,
        identity: MobileAdmissionIdentity,
        marker_directory: str | Path,
        owner_check,
        persist_terminal,
        verify_terminal,
        cancel_upstream,
        lease_duration_ms: int = 25_000,
        heartbeat_seconds: float = 5.0,
        clock_ms=None,
        execution_id: str | None = None,
    ):
        if (not isinstance(ledger, FencedSlotLedger) or not isinstance(lease, SlotLease)
                or not isinstance(target, MobileTarget)
                or not isinstance(identity, MobileAdmissionIdentity)
                or not all(callable(item) for item in
                           (owner_check, persist_terminal, verify_terminal, cancel_upstream))
                or type(lease_duration_ms) is not int
                or not 1 <= lease_duration_ms <= MAX_LEASE_MS
                or type(heartbeat_seconds) not in (int, float)
                or not 0 < heartbeat_seconds <= lease_duration_ms / 3000):
            raise MobileExecutionHold("invalid physical execution configuration")
        try:
            target.validate()
            binding = binding_from_lease(lease)
        except Exception:
            raise MobileExecutionHold("invalid physical execution identity") from None
        if ((lease.runtime_id, lease.generation) !=
                (target.runtime_id, target.runtime_generation)
                or (execution_id is not None and
                    (type(execution_id) is not str or not _HEX32.fullmatch(execution_id)))):
            raise MobileExecutionHold("physical execution target mismatch")

        self.ledger = ledger
        self.target = target
        self.identity = identity
        self.binding = binding
        self.execution_id = execution_id or uuid4().hex
        self.owner_check = owner_check
        self.persist_terminal = persist_terminal
        self.verify_terminal = verify_terminal
        self.cancel_upstream = cancel_upstream
        self.lease_duration_ms = lease_duration_ms
        self.heartbeat_seconds = float(heartbeat_seconds)
        self.clock_ms = clock_ms or (lambda: int(time.time() * 1000))

        self._lease = lease
        self._lease_lock = threading.RLock()
        self._stop = threading.Event()
        self.cancel_event = threading.Event()
        self.lease_lost = threading.Event()
        self._heartbeat: threading.Thread | None = None
        self._effect_started = False
        self._effect_started_at_ms: int | None = None
        self._terminal_verified = False
        self._released = False
        self._completed = False
        self._closed = False
        self._cancel_sent = False

        self.root = Path(marker_directory)
        self.prefix = hashlib.sha256(ledger.runtime_id.encode("utf-8")).hexdigest()
        self.lock_name = f"{self.prefix}.slot-{lease.slot}.lock"
        self.marker_name = f"{self.prefix}.slot-{lease.slot}.inflight"
        self._dir_fd: int | None = None
        self._lock_fd: int | None = None
        self._marker_fd: int | None = None
        self._marker_state = {
            "schema": "assistx-mobile-physical-effect.v1",
            "execution_id": self.execution_id,
            "runtime_id": lease.runtime_id,
            "runtime_generation": lease.generation,
            "slot": lease.slot,
            "epoch": lease.epoch,
            "task_id": lease.task_id,
            "claim_id": lease.claim_id,
            "lease_token_sha256": binding.lease_token_sha256,
            "target_sha256": self.target_sha256,
            "slot_binding_sha256": binding.sha256,
            "state": "reserved",
            "created_at_ms": self._now(),
        }
        self._marker_raw = b""
        self.marker_sha256 = ""
        try:
            self._open_and_mark()
            self._validate_live()
        except Exception:
            self._remove_created_marker()
            self._close_fds()
            raise MobileExecutionHold("physical effect lock unavailable") from None

    @property
    def lease(self) -> SlotLease:
        with self._lease_lock:
            return self._lease

    @property
    def terminal_verified(self) -> bool:
        return self._terminal_verified

    @property
    def effect_started_at_ms(self) -> int | None:
        return self._effect_started_at_ms

    @property
    def target_sha256(self) -> str:
        return hashlib.sha256(_canonical({
            "runtime_id": self.target.runtime_id,
            "runtime_generation": self.target.runtime_generation,
            "artifact_fingerprint": self.target.artifact_fingerprint,
        })).hexdigest()

    def _now(self) -> int:
        value = self.clock_ms()
        if type(value) is not int or value <= 0:
            raise MobileExecutionHold("physical execution clock unavailable")
        return value

    def _open_and_mark(self) -> None:
        if (not self.root.is_absolute() or self.root.is_symlink()
                or self.root.resolve(strict=True) != self.root):
            raise MobileExecutionHold("invalid physical marker directory")
        dir_fd = os.open(
            self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        )
        self._dir_fd = dir_fd
        directory = os.fstat(dir_fd)
        if (not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.geteuid()
                or directory.st_mode & 0o077):
            raise MobileExecutionHold("physical marker directory custody invalid")

        lock_fd = os.open(
            self.lock_name,
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
            0o600,
            dir_fd=dir_fd,
        )
        self._lock_fd = lock_fd
        lock_stat = os.fstat(lock_fd)
        if (not stat.S_ISREG(lock_stat.st_mode) or lock_stat.st_uid != os.geteuid()
                or lock_stat.st_mode & 0o077 or lock_stat.st_nlink != 1):
            raise MobileExecutionHold("physical lock custody invalid")
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise MobileExecutionHold("physical slot already locked") from None

        try:
            os.stat(self.marker_name, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise MobileExecutionHold("unresolved physical effect marker")

        marker_fd = os.open(
            self.marker_name,
            os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=dir_fd,
        )
        self._marker_fd = marker_fd
        marker_stat = os.fstat(marker_fd)
        if (not stat.S_ISREG(marker_stat.st_mode) or marker_stat.st_uid != os.geteuid()
                or marker_stat.st_mode & 0o077 or marker_stat.st_nlink != 1):
            raise MobileExecutionHold("physical marker custody invalid")
        self._write_marker()

    def _write_marker(self) -> None:
        raw = _canonical(self._marker_state)
        marker_fd = self._marker_fd
        dir_fd = self._dir_fd
        if len(raw) > _MAX_MARKER or marker_fd is None or dir_fd is None:
            raise MobileExecutionHold("physical marker invalid")
        os.ftruncate(marker_fd, 0)
        os.lseek(marker_fd, 0, os.SEEK_SET)
        _write_all(marker_fd, raw)
        os.fsync(marker_fd)
        os.fsync(dir_fd)
        self._marker_raw = raw
        self.marker_sha256 = hashlib.sha256(raw).hexdigest()

    def _assert_owned(self) -> None:
        dir_fd = self._dir_fd
        lock_fd = self._lock_fd
        marker_fd = self._marker_fd
        if dir_fd is None or lock_fd is None or marker_fd is None:
            raise MobileExecutionHold("physical effect lock closed")
        directory_stat = os.fstat(dir_fd)
        directory_path_stat = os.stat(self.root, follow_symlinks=False)
        lock_stat = os.fstat(lock_fd)
        marker_stat = os.fstat(marker_fd)
        lock_path_stat = os.stat(self.lock_name, dir_fd=dir_fd, follow_symlinks=False)
        marker_path_stat = os.stat(self.marker_name, dir_fd=dir_fd, follow_symlinks=False)
        if ((directory_stat.st_dev, directory_stat.st_ino) !=
                (directory_path_stat.st_dev, directory_path_stat.st_ino)
                or not stat.S_ISDIR(directory_stat.st_mode)
                or directory_stat.st_uid != os.geteuid() or directory_stat.st_mode & 0o077
                or not stat.S_ISREG(lock_stat.st_mode) or lock_stat.st_uid != os.geteuid()
                or lock_stat.st_mode & 0o077 or lock_stat.st_nlink != 1
                or (lock_stat.st_dev, lock_stat.st_ino) !=
                   (lock_path_stat.st_dev, lock_path_stat.st_ino)
                or not stat.S_ISREG(marker_stat.st_mode) or marker_stat.st_uid != os.geteuid()
                or marker_stat.st_mode & 0o077 or marker_stat.st_nlink != 1
                or (marker_stat.st_dev, marker_stat.st_ino) !=
                   (marker_path_stat.st_dev, marker_path_stat.st_ino)):
            raise MobileExecutionHold("physical effect custody changed")
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise MobileExecutionHold("physical effect lock lost") from None
        raw = os.pread(marker_fd, _MAX_MARKER + 1, 0)
        if raw != self._marker_raw or hashlib.sha256(raw).hexdigest() != self.marker_sha256:
            raise MobileExecutionHold("physical effect marker changed")

    def _owner_attests(self, lease: SlotLease) -> bool:
        return self.owner_check(
            self.target, self.identity, lease, self.binding, self.execution_id,
            self.marker_sha256, self.ledger.owner_receipt_sha256,
        ) is True

    def _validate_live(self) -> SlotLease:
        if self.lease_lost.is_set():
            raise MobileExecutionHold("physical lease renewal lost")
        lease = self.lease
        self._assert_owned()
        self.ledger.validate_effect(lease)
        if not self._owner_attests(lease):
            raise MobileExecutionHold("independent owner custody unavailable")
        return lease

    def check_lock(self, lease: SlotLease, target: MobileTarget,
                   identity: MobileAdmissionIdentity) -> bool:
        """Adapter for MobilePhysicalLeaseCheck.effect_lock_check."""
        try:
            if (target != self.target or identity != self.identity or lease != self.lease
                    or self._closed or self._completed or self.lease_lost.is_set()):
                return False
            self._assert_owned()
            self.ledger.validate_effect(lease)
            return self._owner_attests(lease)
        except Exception:
            return False

    def begin_effect(self) -> threading.Event:
        """Durably fence the effect intent, then start the lease watchdog."""
        try:
            if self._closed or self._effect_started or self._completed:
                raise MobileExecutionHold("physical effect lifecycle invalid")
            self._validate_live()
            # From this point any uncertainty is retained, even if the caller
            # crashes before the upstream request is actually transmitted.
            self._effect_started = True
            self._effect_started_at_ms = self._now()
            self._marker_state["state"] = "effect_may_have_started"
            self._marker_state["effect_started_at_ms"] = self._effect_started_at_ms
            self._write_marker()
            heartbeat = threading.Thread(
                target=self._renew_loop, name=f"mobile-slot-{self.binding.slot}-renew",
                daemon=True,
            )
            self._heartbeat = heartbeat
            heartbeat.start()
            return self.cancel_event
        except Exception:
            self._hold_uncertain()
            raise MobileExecutionHold("physical effect start could not be fenced") from None

    def _renew_loop(self) -> None:
        while not self._stop.wait(self.heartbeat_seconds):
            try:
                current = self.lease
                self._assert_owned()
                self.ledger.validate_effect(current)
                if not self._owner_attests(current):
                    raise MobileExecutionHold("owner custody lost")
                renewed = self.ledger.renew(
                    current, duration_ms=self.lease_duration_ms
                )
                if binding_from_lease(renewed) != self.binding:
                    raise MobileExecutionHold("physical slot binding changed")
                self.ledger.validate_effect(renewed)
                with self._lease_lock:
                    self._lease = renewed
                self._assert_owned()
                if not self._owner_attests(renewed):
                    raise MobileExecutionHold("owner custody lost")
            except Exception:
                self.lease_lost.set()
                self.cancel_event.set()
                self._request_cancel()
                return

    def _request_cancel(self) -> None:
        if self._cancel_sent or self._terminal_verified:
            return
        self._cancel_sent = True
        try:
            self.cancel_upstream(self.execution_id)
        except Exception:
            pass

    def _stop_heartbeat(self) -> None:
        self._stop.set()
        thread = self._heartbeat
        if thread is not None and thread is not threading.current_thread():
            thread.join()

    def _close_fds(self) -> None:
        for name in ("_marker_fd", "_lock_fd", "_dir_fd"):
            fd = getattr(self, name)
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
                setattr(self, name, None)
        self._closed = True

    def _remove_created_marker(self) -> None:
        marker_fd = self._marker_fd
        dir_fd = self._dir_fd
        if marker_fd is None or dir_fd is None:
            return
        try:
            current = os.stat(self.marker_name, dir_fd=dir_fd, follow_symlinks=False)
            marker = os.fstat(marker_fd)
            if (current.st_dev, current.st_ino) == (marker.st_dev, marker.st_ino):
                os.unlink(self.marker_name, dir_fd=dir_fd)
                os.fsync(dir_fd)
        except OSError:
            pass

    def _remove_marker(self) -> None:
        self._assert_owned()
        dir_fd = self._dir_fd
        if dir_fd is None:
            raise MobileExecutionHold("physical marker directory closed")
        os.unlink(self.marker_name, dir_fd=dir_fd)
        os.fsync(dir_fd)

    def _hold_uncertain(self) -> None:
        self._stop_heartbeat()
        if self._effect_started and not self._released:
            self._request_cancel()
        # Do not remove the marker or release the SQLite lease after an effect
        # may have started. Closing the flock is safe because the marker stays.
        self._close_fds()

    def release_before_effect(self) -> None:
        """Release only when the transport boundary was never crossed."""
        try:
            if self._effect_started or self._closed or self._completed:
                raise MobileExecutionHold("effect may already have started")
            lease = self._validate_live()
            self.ledger.release(lease)
            self._released = True
            self._remove_marker()
            self._completed = True
            self._close_fds()
        except Exception:
            self._hold_uncertain()
            raise MobileExecutionHold("pre-effect release unconfirmed") from None

    def _validate_terminal(
        self, terminal: MobileTerminalObservation, response: bytes
    ) -> None:
        lease = self.lease
        if (not isinstance(terminal, MobileTerminalObservation)
                or type(terminal.runtime_generation) is not int
                or type(terminal.slot) is not int or type(terminal.epoch) is not int
                or type(terminal.terminal) is not bool
                or terminal.execution_id != self.execution_id
                or terminal.runtime_id != lease.runtime_id
                or terminal.runtime_generation != lease.generation
                or terminal.artifact_fingerprint != self.target.artifact_fingerprint
                or terminal.slot != lease.slot or terminal.epoch != lease.epoch
                or terminal.lease_token_sha256 != self.binding.lease_token_sha256
                or terminal.response_sha256 != hashlib.sha256(response).hexdigest()
                or not isinstance(terminal.finish_reason, str)
                or not _FINISH_REASON.fullmatch(terminal.finish_reason)
                or terminal.terminal is not True):
            raise MobileExecutionHold("native terminal identity or response invalid")

    def _validate_receipt(
        self, receipt: MobileTerminalPersistenceReceipt,
        terminal: MobileTerminalObservation,
    ) -> None:
        now = self._now()
        started_at_ms = self._effect_started_at_ms
        if (started_at_ms is None
                or not isinstance(receipt, MobileTerminalPersistenceReceipt)
                or not _HEX32.fullmatch(receipt.journal_id)
                or receipt.execution_id != self.execution_id
                or receipt.target_sha256 != self.target_sha256
                or receipt.slot_binding_sha256 != self.binding.sha256
                or receipt.response_sha256 != terminal.response_sha256
                or type(receipt.persisted_at_ms) is not int
                or receipt.persisted_at_ms < started_at_ms
                or receipt.persisted_at_ms > now + 2_500
                or type(receipt.witness_generation) is not int
                or receipt.witness_generation < 1
                or not _SHA256.fullmatch(receipt.witness_root_sha256)
                or not re.fullmatch(r"[0-9a-f]{128}\Z", receipt.signature)
                or receipt.durable is not True):
            raise MobileExecutionHold("terminal persistence receipt invalid")

    def finish(
        self,
        terminal: MobileTerminalObservation,
        response: bytes,
    ) -> MobileTerminalPersistenceReceipt:
        """Persist and verify terminal evidence before releasing the slot."""
        try:
            if (not self._effect_started or self._closed or self._completed
                    or not isinstance(response, bytes) or not 1 <= len(response) <= _MAX_RESPONSE):
                raise MobileExecutionHold("terminal completion lifecycle invalid")
            self._validate_terminal(terminal, response)
            self._validate_live()
            receipt = self.persist_terminal(
                self.execution_id, self.target, self.identity, self.binding,
                terminal, response,
            )
            self._validate_receipt(receipt, terminal)
            if self.verify_terminal(receipt, terminal) is not True:
                raise MobileExecutionHold("independent terminal witness rejected")
            self._terminal_verified = True
            self._marker_state.update({
                "state": "terminal_persisted",
                "journal_id": receipt.journal_id,
                "response_sha256": receipt.response_sha256,
                "witness_generation": receipt.witness_generation,
                "witness_root_sha256": receipt.witness_root_sha256,
                "terminal_persisted_at_ms": receipt.persisted_at_ms,
            })
            self._write_marker()
            self._stop_heartbeat()
            if self.lease_lost.is_set():
                raise MobileExecutionHold("physical lease lost during terminal persistence")
            lease = self._validate_live()
            self.ledger.release(lease)
            self._released = True
            self._remove_marker()
            self._completed = True
            self._close_fds()
            return receipt
        except Exception:
            self._hold_uncertain()
            raise MobileExecutionHold("terminal persistence or physical release unconfirmed") from None

    def close(self) -> None:
        if self._closed or self._completed:
            return
        if self._effect_started:
            self._hold_uncertain()
        else:
            self.release_before_effect()

    def __enter__(self) -> "MobilePhysicalEffectLease":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        if not self._closed and not self._completed:
            self.close()
