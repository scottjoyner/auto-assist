"""Deterministic renderer for already-authorized, scoped mobile evidence.

This is not a model, geocoder, database probe, or independent sensor verifier.
It performs no network, storage, fleet-tool or provider operation. The trusted
installer must still supply the signed device verifier and readiness gate.
"""
from __future__ import annotations

import time
from uuid import uuid4

from .mobile_standard_agent import (
    LocationFix, LocationPlace, LocationTrip, LocationSync,
    StandardLocationRequest, StandardAgentResponse,
)

_FIX_UNAVAILABLE = {
    "unauthorized": "Location permission is unavailable on the device.",
    "stale": "The device location is too old or has an invalid timestamp.",
    "invalid": "The device location did not meet the validity or accuracy requirements.",
    "missing": "The device has not supplied a usable location fix.",
}
_CATEGORIES = {
    "home": "home", "work": "work", "gym": "a gym or exercise location",
    "dining": "a dining location", "shopping": "a shopping location",
    "healthcare": "a healthcare location", "entertainment": "an entertainment location",
    "outdoors": "an outdoor location", "frequent": "a frequent location",
    "other": "another saved location",
}


def _fix(evidence, elapsed_ms: int) -> tuple[str, bool]:
    if evidence.fixState != "available":
        return _FIX_UNAVAILABLE[evidence.fixState], False
    age = evidence.freshnessSeconds + elapsed_ms // 1000
    return f"The device reports a usable location fix approximately {age} seconds old.", True


def _place(evidence: LocationPlace, query: str, elapsed_ms: int) -> tuple[str, bool]:
    fix, available = _fix(evidence, elapsed_ms)
    if not available:
        return fix + " I cannot determine your saved place.", False
    if evidence.placeState == "ambiguous":
        return "The device reports overlapping possible saved places. I cannot distinguish them reliably.", False
    if evidence.placeState == "unknown":
        return "The device reports no confirmed saved-place match. Your current place is unknown.", False
    if evidence.placeState == "unavailable":
        return "A location fix is available, but saved-place matching is unavailable.", False
    category = _CATEGORIES[evidence.placeCategory]
    target = ("home" if query in {"am i at home", "am i home"} else
              "work" if query in {"am i at work", "am i at the office"} else None)
    if target is not None and evidence.placeCategory == target:
        answer = f"The device reports a provisional match to your saved {category} location."
    elif target is not None:
        answer = f"The device reports a provisional match to {category}, rather than the requested {target} category."
    else:
        answer = f"The device reports a provisional match to {category}."
    return answer + " This does not verify a visit, exact address, or your physical presence.", True


def _trip(evidence: LocationTrip, query: str) -> tuple[str, bool]:
    mode = evidence.motionMode
    if query in {"am i driving", "am i driving right now"}:
        if mode == "automotive":
            return ("The device reports high-confidence automotive activity. "
                    "It cannot tell whether you are the driver or a passenger."), True
        if mode == "unknown":
            return ("Automotive activity is unknown. GPS movement alone cannot establish "
                    "whether you are driving or riding in a vehicle."), False
        return (f"The device classifies its current motion as {mode}, not automotive. "
                "This does not independently establish whether you are driving."), True
    if query in {"am i walking", "am i stationary"}:
        expected = "walking" if query == "am i walking" else "stationary"
        if mode == "unknown":
            return f"The device does not have a high-confidence motion classification for {expected}.", False
        return (f"The device reports high-confidence {mode} activity. "
                "That is a device classification, not independently verified personal activity."), True
    if query == "am i moving":
        if evidence.activity == "unknown":
            return "Current GPS movement evidence is unknown.", False
        return (f"The device reports {evidence.activity} GPS activity. "
                "This alone does not establish travel mode."), True
    if query in {"am i on a trip", "am i in transit", "what is my trip status"}:
        if evidence.trip == "unknown":
            return "The device has insufficient evidence to determine trip status.", False
        return (f"The device reports a {evidence.trip} trip state. "
                "This is a local classification, not an independently verified trip."), True
    if mode == "unknown":
        return "The device has no high-confidence travel-mode classification.", False
    return (f"The device reports high-confidence {mode} activity. "
            "Travel mode and driver role have not been independently verified."), True


def _sync(evidence: LocationSync, query: str, elapsed_ms: int) -> tuple[str, bool]:
    count = evidence.localQueueCount
    age = evidence.historicalAcknowledgementAgeSeconds
    queue = ("The local queue count is unknown." if count is None else
             f"The device reports {count:,} locally queued location events.")
    ack = ("No usable historical acknowledgement age was supplied." if age is None else
           f"The last reported historical acknowledgement was approximately {age + elapsed_ms // 1000:,} seconds ago.")
    limit = " This does not verify current server connectivity or durable database persistence."
    backlog = query in {"what is my location backlog", "how many location events are queued"}
    return queue + ("" if backlog else " " + ack) + limit, backlog and count is not None


def run_location_evidence(body: StandardLocationRequest, *, clock_ms=None) -> dict:
    """Render only typed facts; no probabilistic inference or tool dispatch."""
    started = time.monotonic()
    clock = clock_ms or (lambda: int(time.time() * 1000))
    # Revalidate in case an internal caller bypassed normal construction.
    body = StandardLocationRequest.model_validate(body.model_dump())
    now = clock()
    elapsed_ms = now - body.observed_at_ms
    query = " ".join(body.query.lower().strip().strip("?! .").split())
    evidence = body.evidence
    if not body.is_fresh(now):
        answer, complete = "The submitted location evidence expired. Obtain a fresh device observation.", False
    elif isinstance(evidence, LocationFix):
        answer, complete = _fix(evidence, elapsed_ms)
    elif isinstance(evidence, LocationPlace):
        answer, complete = _place(evidence, query, elapsed_ms)
    elif isinstance(evidence, LocationTrip):
        answer, complete = _trip(evidence, query)
    elif isinstance(evidence, LocationSync):
        answer, complete = _sync(evidence, query, elapsed_ms)
    else:
        raise ValueError("unsupported location evidence")
    result = StandardAgentResponse.model_validate({
        "schema_version": "agent-response.v1",
        "request_id": uuid4().hex,
        "status": "completed" if complete else "partial",
        "answer": answer,
        "stop_reason": None if complete else "evidence_incomplete",
        "activity": [],
        "verification": {"status": "not_checked", "scope": None, "reason": None},
        "metrics": {"duration_ms": max(0, round((time.monotonic() - started) * 1000)),
                    "model_calls": 0, "tool_calls": 0},
    })
    return result.model_dump(mode="json")
