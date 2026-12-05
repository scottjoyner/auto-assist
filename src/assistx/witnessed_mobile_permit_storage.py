"""Opt-in mobile permit persistence under the shared witnessed authority.

This is an in-process storage adapter, not a public service or execution grant.
Only an already verified MobileBrokerAdmission may call the port. It does not
replace the physical-slot or encrypted terminal ledger. A deployment needs an
explicit custody/migration decision; never initialize a second spend authority.
"""
from __future__ import annotations

import re
import sqlite3
import time

from .inference_attempt_ledger import AttemptDenied
from .inference_attempt_recovery import RecoverableWitnessedAttemptLedger

# Install only while initializing a fresh, explicitly approved authority, BEFORE
# computing its initial witness root. No automatic migration/reseed is provided.
MOBILE_WITNESSED_SCHEMA = """
CREATE TABLE mobile_reservations (
    request_sha256 TEXT PRIMARY KEY NOT NULL,
    attempt_id TEXT NOT NULL UNIQUE,
    plan_sha256 TEXT NOT NULL,
    reserved_at_ms INTEGER NOT NULL CHECK(reserved_at_ms > 0),
    permit_version INTEGER NOT NULL CHECK(permit_version IN (1,2)),
    dispatched_at_ms INTEGER CHECK(dispatched_at_ms >= reserved_at_ms),
    slot_binding_sha256 TEXT CHECK(slot_binding_sha256 IS NULL OR dispatched_at_ms IS NOT NULL),
    CHECK(dispatched_at_ms IS NULL OR (permit_version=1 AND slot_binding_sha256 IS NULL)
          OR (permit_version=2 AND slot_binding_sha256 IS NOT NULL))
);
CREATE TABLE mobile_phase_permits (
    permit_id TEXT PRIMARY KEY NOT NULL,
    request_sha256 TEXT NOT NULL REFERENCES mobile_reservations(request_sha256),
    phase TEXT NOT NULL CHECK(phase IN ('preflight','dispatch')),
    UNIQUE(request_sha256, phase)
);
"""

_HEX = re.compile(r"[0-9a-f]{32}\Z")
_SHA = re.compile(r"[0-9a-f]{64}\Z")


def _validate(attempt_id, request_sha256, plan_sha256, permit_id, now_ms):
    if (not all(type(v) is str and _HEX.fullmatch(v) for v in (attempt_id, permit_id))
            or not all(type(v) is str and _SHA.fullmatch(v) for v in (request_sha256, plan_sha256))
            or type(now_ms) is not int or not 0 < now_ms < 2**63):
        raise AttemptDenied("mobile_permit_storage_identity_invalid")


def _fresh(now_ms):
    # Limit age after lock acquisition and after witness acknowledgement.
    # This cannot prove a live claim/slot after CAS; the physical executor
    # must independently recheck those before any external effect.
    if not 0 <= int(time.time()*1000) - now_ms <= 2000:
        raise AttemptDenied("mobile_permit_storage_time_hold")


class WitnessedMobilePermitStorage:
    """Private MobileBrokerAdmission ledger-shaped port over ONE shared store."""

    def __init__(self, authority: RecoverableWitnessedAttemptLedger):
        if not isinstance(authority, RecoverableWitnessedAttemptLedger):
            raise AttemptDenied("recoverable_witnessed_ledger_required")
        self._authority = authority

    def reserve(self, *, attempt_id, request_sha256, plan_sha256,
                preflight_permit_id, now_ms):
        return self._reserve(attempt_id=attempt_id, request_sha256=request_sha256,
                             plan_sha256=plan_sha256, preflight_permit_id=preflight_permit_id,
                             now_ms=now_ms, permit_version=1)

    def reserve_slot_bound(self, *, attempt_id, request_sha256, plan_sha256,
                           preflight_permit_id, now_ms):
        return self._reserve(attempt_id=attempt_id, request_sha256=request_sha256,
                             plan_sha256=plan_sha256, preflight_permit_id=preflight_permit_id,
                             now_ms=now_ms, permit_version=2)

    def _reserve(self, *, attempt_id, request_sha256, plan_sha256,
                 preflight_permit_id, now_ms, permit_version):
        _validate(attempt_id, request_sha256, plan_sha256, preflight_permit_id, now_ms)
        try:
            with self._authority._transaction() as conn:
                _fresh(now_ms)
                conn.execute(
                    "INSERT INTO mobile_reservations "
                    "(request_sha256,attempt_id,plan_sha256,reserved_at_ms,permit_version) VALUES(?,?,?,?,?)",
                    (request_sha256, attempt_id, plan_sha256, now_ms, permit_version),
                )
                conn.execute(
                    "INSERT INTO mobile_phase_permits VALUES(?,?,'preflight')",
                    (preflight_permit_id, request_sha256),
                )
            # If acknowledgement was slow the durable spend remains. No retry.
            _fresh(now_ms)
        except sqlite3.Error:
            raise AttemptDenied("mobile_reservation_unavailable") from None

    def mark_dispatch_bound(self, *, attempt_id, request_sha256, plan_sha256,
                            dispatch_permit_id, now_ms):
        return self._mark_dispatch(attempt_id=attempt_id, request_sha256=request_sha256,
                                   plan_sha256=plan_sha256, dispatch_permit_id=dispatch_permit_id,
                                   now_ms=now_ms, slot_binding_sha256=None)

    def mark_dispatch_slot_bound(self, *, attempt_id, request_sha256, plan_sha256,
                                 dispatch_permit_id, now_ms, slot_binding_sha256):
        if type(slot_binding_sha256) is not str or not _SHA.fullmatch(slot_binding_sha256):
            raise AttemptDenied("mobile_slot_binding_invalid")
        return self._mark_dispatch(attempt_id=attempt_id, request_sha256=request_sha256,
                                   plan_sha256=plan_sha256, dispatch_permit_id=dispatch_permit_id,
                                   now_ms=now_ms, slot_binding_sha256=slot_binding_sha256)

    def _mark_dispatch(self, *, attempt_id, request_sha256, plan_sha256,
                       dispatch_permit_id, now_ms, slot_binding_sha256):
        _validate(attempt_id, request_sha256, plan_sha256, dispatch_permit_id, now_ms)
        try:
            with self._authority._transaction() as conn:
                _fresh(now_ms)
                changed = conn.execute(
                    "UPDATE mobile_reservations SET dispatched_at_ms=?,slot_binding_sha256=? "
                    "WHERE request_sha256=? AND attempt_id=? AND plan_sha256=? "
                    "AND dispatched_at_ms IS NULL AND reserved_at_ms<=? AND permit_version=? "
                    "AND EXISTS (SELECT 1 FROM mobile_phase_permits p "
                    "WHERE p.request_sha256=mobile_reservations.request_sha256 "
                    "AND p.phase='preflight')",
                    (now_ms, slot_binding_sha256, request_sha256, attempt_id, plan_sha256, now_ms,
                     2 if slot_binding_sha256 is not None else 1),
                ).rowcount
                if changed != 1:
                    raise AttemptDenied("mobile_dispatch_binding_denied")
                conn.execute(
                    "INSERT INTO mobile_phase_permits VALUES(?,?,'dispatch')",
                    (dispatch_permit_id, request_sha256),
                )
            _fresh(now_ms)
        except sqlite3.Error:
            raise AttemptDenied("mobile_dispatch_storage_unavailable") from None
