import pytest

from assistx.location_evidence_runner import run_location_evidence
from assistx.mobile_standard_agent import StandardLocationRequest, _LOCATION_QUESTIONS

NOW = 100000


def render(query, evidence, *, now=NOW, observed=NOW):
    request = StandardLocationRequest.model_validate({
        "schema_version": "agent-location-request.v1", "request_id": "a"*32,
        "device_handle": "device:v1:"+"b"*32, "observed_at_ms": observed,
        "query": query, "evidence": evidence,
    })
    result = run_location_evidence(request, clock_ms=lambda: now)
    assert result["metrics"]["model_calls"] == result["metrics"]["tool_calls"] == 0
    assert result["activity"] == []
    assert result["verification"] == {"status":"not_checked","scope":None,"reason":None}
    assert "device:v1:" not in result["answer"]
    return result


def place(**kwargs):
    return dict({"tool":"location.resolve", "fixState":"available", "freshnessSeconds":5,
                 "placeState":"provisionalMatch", "placeCategory":"work"}, **kwargs)


def trip(**kwargs):
    return dict({"tool":"location.trip_status", "activity":"moving","trip":"active",
                 "motionMode":"automotive","motionConfidence":"high","travelModeVerified":False}, **kwargs)


def sync(**kwargs):
    return dict({"tool":"location.sync_health","localQueueCount":54000,
                 "historicalAcknowledgementAgeSeconds":60,"serverPersistenceVerified":False}, **kwargs)


def test_explicit_home_work_ambiguity_and_unavailable_fix():
    assert "saved work" in render("Am I at work?", place())["answer"]
    assert "rather than" in render("Am I home?", place())["answer"]
    result = render("Where am I?", place(placeState="ambiguous", placeCategory=None))
    assert result["status"] == "partial"
    assert "overlapping" in result["answer"]
    result = render("Where am I?", place(fixState="unauthorized", placeState="unavailable", placeCategory=None))
    assert "permission" in result["answer"]
    assert result["status"] == "partial"


def test_driving_is_not_driver_identity_and_unknown_abstains():
    result = render("Am I driving?", trip())
    assert "driver or a passenger" in result["answer"]
    assert result["status"] == "completed"
    result = render("Am I driving?", trip(motionMode="unknown",motionConfidence=None))
    assert result["status"] == "partial"
    assert "GPS movement alone" in result["answer"]


def test_sync_backlog_is_not_server_health():
    result = render("How many location events are queued?", sync())
    assert "54,000" in result["answer"]
    assert result["status"] == "completed"
    result = render("Is my location syncing?", sync())
    assert result["status"] == "partial"
    assert "historical acknowledgement" in result["answer"]
    assert "does not verify current server connectivity" in result["answer"]
    result = render("How many location events are queued?", sync(localQueueCount=None))
    assert result["status"] == "partial"
    assert "unknown" in result["answer"]


def test_expired_envelope_and_fix_never_render_old_match():
    for now, evidence in [(NOW+30001, place()), (NOW+1001, place(freshnessSeconds=119))]:
        result = render("Am I at work?", evidence, now=now)
        assert result["status"] == "partial"
        assert "expired" in result["answer"]
        assert "saved work" not in result["answer"]


@pytest.mark.parametrize("tool,query", [(tool,q) for tool,queries in _LOCATION_QUESTIONS.items() for q in sorted(queries)])
def test_every_scoped_question_has_a_zero_inference_answer(tool, query):
    evidence = {"location.resolve":place(), "location.trip_status":trip(), "location.sync_health":sync(),
                "location.current":{"tool":"location.current","fixState":"available","freshnessSeconds":5}}[tool]
    assert render(query, evidence)["answer"]
