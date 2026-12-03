"""Opt-in mobile contract for an isolated read-only agent runner.

Production registration deliberately supplies no runner. Admission and
operator approval must be implemented by the trusted server-side installer;
client requests cannot configure endpoints, tools, permissions or budgets.
"""
from __future__ import annotations

from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .lfm3_agent_canary import final_answer
import json


class StrictWire(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class StandardAgentRequest(StrictWire):
    query: str = Field(min_length=1, max_length=3000)

    @model_validator(mode="after")
    def nonblank(self):
        if not self.query.strip():
            raise ValueError("query required")
        return self


class Activity(StrictWire):
    step: int = Field(ge=1, le=4)
    action: Literal["fleet_status", "runtime_health", "delegate", "sync_receipts", "knowledge_search", "storage_inventory", "compute_inventory"]
    status: Literal["ok", "unavailable"]
    duration_ms: int = Field(ge=0)
    error: Literal["timeout", "transport", "incomplete", "invalid_response",
                   "reasoning_rejected", "identity_mismatch", "tool_error"] | None

    @model_validator(mode="after")
    def consistent(self):
        if (self.error is None) != (self.status == "ok"):
            raise ValueError("inconsistent tool status")
        return self


class VerificationWire(StrictWire):
    status: Literal["not_checked", "verified", "corrected", "failed"]
    scope: Literal["inclusive_integer_sum"] | None
    reason: Literal["delegate_unverified", "delegate_mismatch", "health_unverified",
                    "delegate_unverified,health_unverified",
                    "delegate_mismatch,health_unverified", "verifier_error"] | None


class Metrics(StrictWire):
    duration_ms: int = Field(ge=0)
    model_calls: int = Field(ge=0, le=5)
    tool_calls: int = Field(ge=0, le=4)


class StandardAgentResponse(StrictWire):
    schema_version: Literal["agent-response.v1"]
    request_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    status: Literal["completed", "partial", "blocked"]
    answer: str = Field(min_length=1, max_length=6200)
    stop_reason: Literal["elapsed_budget", "tool_budget", "controller_invalid_route",
                         "controller_timeout", "controller_transport",
                         "controller_incomplete", "controller_invalid_response",
                         "controller_reasoning_rejected", "controller_identity_mismatch",
                         "controller_tool_error", "final_unavailable",
                         "verification_failed", "verification_corrected", "evidence_incomplete"] | None
    activity: list[Activity] = Field(max_length=4)
    verification: VerificationWire
    metrics: Metrics

    @model_validator(mode="after")
    def validate_receipt(self):
        if self.metrics.tool_calls != len(self.activity):
            raise ValueError("tool count mismatch")
        if [x.step for x in self.activity] != list(range(1, len(self.activity) + 1)):
            raise ValueError("invalid step sequence")
        if len({x.action for x in self.activity}) != len(self.activity):
            raise ValueError("duplicate tool")
        if self.status == "completed" and (self.stop_reason is not None or
            any(x.status != "ok" for x in self.activity) or
            self.verification.status in ("corrected", "failed")):
            raise ValueError("inconsistent completion status")
        if self.verification.status == "verified" and self.verification.scope is None:
            raise ValueError("verification scope required")
        final_answer(json.dumps({"answer": self.answer}))
        return self


# Separate location-aware protocol. v1 query-only request/response are unchanged.
# Client observations are unverified claims, not server-side tool receipts.
class LocationFix(StrictWire):
    tool: Literal["location.current"]
    fixState: Literal["available", "unauthorized", "stale", "invalid", "missing"]
    freshnessSeconds: int | None = Field(default=None, ge=0, le=2_147_483_647)

    @model_validator(mode="after")
    def valid_fix(self):
        if self.fixState == "available" and (self.freshnessSeconds is None or self.freshnessSeconds > 120):
            raise ValueError("invalid fix freshness")
        return self


class LocationPlace(StrictWire):
    tool: Literal["location.resolve"]
    fixState: Literal["available", "unauthorized", "stale", "invalid", "missing"]
    freshnessSeconds: int | None = Field(default=None, ge=0, le=2_147_483_647)
    placeState: Literal["provisionalMatch", "unknown", "ambiguous", "unavailable"]
    placeCategory: Literal["home", "work", "gym", "dining", "shopping", "healthcare",
                           "entertainment", "outdoors", "frequent", "other"] | None = None

    @model_validator(mode="after")
    def consistent_place(self):
        if self.fixState == "available":
            if self.freshnessSeconds is None or self.freshnessSeconds > 120:
                raise ValueError("invalid fix freshness")
        elif self.placeState != "unavailable":
            raise ValueError("place requires current fix")
        if (self.placeState == "provisionalMatch") != (self.placeCategory is not None):
            raise ValueError("inconsistent place category")
        return self


class LocationTrip(StrictWire):
    tool: Literal["location.trip_status"]
    activity: Literal["moving", "stationary", "unknown"]
    trip: Literal["active", "inactive", "unknown"]
    motionMode: Literal["automotive", "walking", "running", "cycling", "stationary", "unknown"]
    motionConfidence: Literal["high"] | None = None
    travelModeVerified: Literal[False]

    @model_validator(mode="after")
    def consistent_motion(self):
        if (self.motionMode == "unknown") != (self.motionConfidence is None):
            raise ValueError("inconsistent motion confidence")
        return self


class LocationSync(StrictWire):
    tool: Literal["location.sync_health"]
    localQueueCount: int | None = Field(default=None, ge=0, le=2_147_483_647)
    historicalAcknowledgementAgeSeconds: int | None = Field(default=None, ge=0, le=2_147_483_647)
    serverPersistenceVerified: Literal[False]


_LOCATION_QUESTIONS = {
    "location.resolve": {"where am i", "where am i right now", "what is my current location",
        "what's my current location", "am i at home", "am i at work", "am i at home or at work",
        "am i at home or work", "am i home", "am i at the office", "am i home or at work"},
    "location.current": {"is my location available", "do you have my location", "how fresh is my location"},
    "location.trip_status": {"am i driving", "am i driving right now", "am i walking", "am i stationary",
        "am i on a trip", "am i in transit", "what is my trip status", "what is my travel mode", "am i moving"},
    "location.sync_health": {"is location data syncing", "is my location syncing", "are location uploads working",
        "is location sync working", "what is my location backlog", "how many location events are queued",
        "what is my location sync status"},
}


class StandardLocationRequest(StrictWire):
    schema_version: Literal["agent-location-request.v1"]
    request_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    # Opaque enrolled-device handle, not a caller-selected owner identity.
    device_handle: str = Field(pattern=r"^device:v1:[0-9a-f]{32}$")
    observed_at_ms: int = Field(ge=0, le=9_007_199_254_740_991)
    query: str = Field(min_length=1, max_length=300)
    evidence: LocationFix | LocationPlace | LocationTrip | LocationSync = Field(discriminator="tool")

    @model_validator(mode="after")
    def question_scope(self):
        normalized = " ".join(self.query.lower().strip().strip("?! .").split())
        if normalized not in _LOCATION_QUESTIONS[self.evidence.tool]:
            raise ValueError("question outside location scope")
        return self

    def is_fresh(self, now_ms: int) -> bool:
        # Envelope lifetime is distinct from the age of the underlying fix.
        elapsed = now_ms - self.observed_at_ms
        if not 0 <= elapsed <= 30_000:
            return False
        if isinstance(self.evidence, (LocationFix, LocationPlace)) and self.evidence.fixState == "available":
            return self.evidence.freshnessSeconds * 1000 + elapsed <= 120_000
        return True


class SignedLocationDeviceVerifier:
    """Optional installer-owned HMAC verifier; not registered in production.

    Lookup must return an independently enrolled, owner-bound per-device key.
    Nonce storage is process-local and bounded; restart/multi-worker replay
    protection requires an external durable authority before deployment.
    """
    MAX_NONCES = 4096
    WINDOW_MS = 30_000
    PATHS = {
        "GET": "/api/v1/agent/standard/location/capabilities",
        "POST": "/api/v1/agent/standard/location/responses",
    }

    def __init__(self, key_lookup, *, clock_ms=None):
        import threading
        import time
        self._lookup = key_lookup
        self._clock = clock_ms or (lambda: int(time.time() * 1000))
        self._lock = threading.Lock()
        self._seen = {}

    def __call__(self, request, owner: str, body: StandardLocationRequest | None) -> bool:
        import hashlib
        import hmac
        import re
        try:
            method = "GET" if body is None else "POST"
            path = self.PATHS[method]
            if request.method != method or request.url.path != path or request.url.query:
                return False
            def one_header(name):
                values = request.headers.getlist(name)
                if len(values) != 1:
                    raise ValueError("missing or repeated header")
                return values[0]
            handle = one_header("x-kipnerter-device-handle")
            nonce = one_header("x-kipnerter-device-nonce")
            timestamp = one_header("x-kipnerter-device-timestamp-ms")
            signature = one_header("x-kipnerter-device-signature")
            if (not re.fullmatch(r"device:v1:[0-9a-f]{32}", handle)
                    or not re.fullmatch(r"[0-9a-f]{32}", nonce)
                    or not re.fullmatch(r"[0-9]{1,16}", timestamp)
                    or not re.fullmatch(r"sha256=[0-9a-f]{64}", signature)):
                return False
            ts = int(timestamp)
            now = self._clock()
            if not 0 <= now - ts <= self.WINDOW_MS:
                return False
            if body is not None and (body.device_handle != handle or body.request_id != nonce
                                      or body.observed_at_ms > ts or not body.is_fresh(now)):
                return False
            wire = b"" if body is None else request.state.standard_location_wire
            if not isinstance(wire, bytes) or len(wire) > 4096:
                return False
            key = self._lookup(owner, handle)
            if not isinstance(key, bytes) or len(key) < 32:
                return False
            message = ("kipnerter-standard-location-v1\n" + method + "\n" + path + "\n"
                       + owner + "\n" + handle + "\n" + timestamp + "\n" + nonce + "\n").encode() + wire
            expected = "sha256=" + hmac.new(key, message, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(signature, expected):
                return False
            with self._lock:
                now = self._clock()
                if not 0 <= now - ts <= self.WINDOW_MS:
                    return False
                self._seen = {k: v for k, v in self._seen.items() if v >= now}
                identity = (owner, handle, nonce)
                if identity in self._seen or len(self._seen) >= self.MAX_NONCES:
                    return False
                self._seen[identity] = ts + self.WINDOW_MS
            return True
        except Exception:
            return False
