"""Hermetic coverage for voice auth-state / status-event normalization helpers."""

from __future__ import annotations

import pytest

from assistx.voice_contract import (
    ADMIN_VOICE_OVERRIDE,
    AUTHENTICATED_SCOTT,
    REGISTERED_USER_UNVERIFIED,
    REJECTED,
    UNKNOWN_SPEAKER,
    CanonicalVoiceEventIn,
    authorize_voice_event,
    normalize_auth_state,
    normalize_voice_event,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("  AUTHENTICATED_SCOTT\n", AUTHENTICATED_SCOTT),
        ("Not_Scott_Known", REGISTERED_USER_UNVERIFIED),
        ("UNKNOWN_UNVERIFIED", UNKNOWN_SPEAKER),
        ("   ", UNKNOWN_SPEAKER),
        (0, UNKNOWN_SPEAKER),
        (["authenticated_scott"], UNKNOWN_SPEAKER),
    ],
)
def test_auth_state_aliases_and_unusable_values_fail_closed(raw, expected) -> None:
    assert normalize_auth_state(raw) == expected


def test_actor_auth_state_is_authoritative_over_metadata_claims() -> None:
    body = CanonicalVoiceEventIn(
        event_id="evt-authority",
        event_type="task_created",
        actor={"user_id": "scott", "auth_state": REJECTED},
        metadata={
            "auth_state": AUTHENTICATED_SCOTT,
            "speaker_auth_state": ADMIN_VOICE_OVERRIDE,
            "actor": {"auth_state": AUTHENTICATED_SCOTT},
        },
    )

    event = normalize_voice_event(body)
    decision = authorize_voice_event(
        event["event_type"],
        event["actor"]["auth_state"],
        event["auto_dispatch"],
    )
    assert event["actor"]["auth_state"] == REJECTED
    assert decision.audit_only is True
    assert decision.create_executable_task is False


def test_unrecognized_actor_auth_state_fails_closed_despite_trusted_metadata() -> None:
    body = CanonicalVoiceEventIn(
        event_id="evt-bogus-actor",
        event_type="task_created",
        actor={"auth_state": "forged_trusted_value"},
        metadata={"auth_state": AUTHENTICATED_SCOTT},
    )

    event = normalize_voice_event(body)
    decision = authorize_voice_event(
        event["event_type"],
        event["actor"]["auth_state"],
        event["auto_dispatch"],
    )
    assert event["actor"]["auth_state"] == UNKNOWN_SPEAKER
    assert decision.review_required is True
    assert decision.create_executable_task is False


def test_metadata_speaker_auth_state_is_used_when_actor_is_silent() -> None:
    body = CanonicalVoiceEventIn(
        event_id="evt-speaker-state",
        event_type="voice_chat",
        metadata={"speaker_auth_state": " ADMIN_VOICE_OVERRIDE "},
    )

    event = normalize_voice_event(body)
    assert event["actor"]["auth_state"] == ADMIN_VOICE_OVERRIDE
    assert event["metadata"]["auth_state"] == ADMIN_VOICE_OVERRIDE
    assert normalize_auth_state(body.metadata.get("speaker_auth_state")) == ADMIN_VOICE_OVERRIDE


def test_metadata_actor_mapping_only_fills_missing_identity_fields() -> None:
    original_metadata = {
        "actor": {"user_id": "spoofed", "device_id": "mic-1"},
        "auth_state": "unknown_unverified",
    }
    body = CanonicalVoiceEventIn(
        event_id="evt-actor-merge",
        event_type="task_created",
        actor={"user_id": "scott"},
        metadata=original_metadata,
    )

    event = normalize_voice_event(body)
    assert event["actor"]["user_id"] == "scott"
    assert event["actor"]["device_id"] == "mic-1"
    assert event["actor"]["auth_state"] == UNKNOWN_SPEAKER
    assert original_metadata["actor"]["user_id"] == "spoofed"


def test_links_supply_correlation_id_and_event_type_is_canonicalized() -> None:
    body = CanonicalVoiceEventIn(
        event_id="evt-links",
        event_type="  Meeting_Transcript  ",
        auto_dispatch=False,
        links=[{"rel": "correlation_id", "href": "corr-from-link-7"}],
        metadata={},
    )

    event = normalize_voice_event(body)
    decision = authorize_voice_event(
        event["event_type"],
        event["actor"]["auth_state"],
        event["auto_dispatch"],
    )
    assert event["correlation_id"] == "corr-from-link-7"
    assert event["event_type"] == "meeting_transcript"
    assert event["text"] == ""
    assert decision.policy_action == "review_required"
    assert decision.auto_dispatch is False


@pytest.mark.parametrize("event_type", ["", "   ", "not_a_real_event"])
def test_unknown_event_type_never_executes_even_when_trusted(event_type: str) -> None:
    decision = authorize_voice_event(event_type, AUTHENTICATED_SCOTT, True)

    assert decision.create_executable_task is False
    assert decision.allow_cancellation is False
    assert decision.create_review_task is False
    assert decision.auto_dispatch is False
    assert decision.policy_action == "record_only"
