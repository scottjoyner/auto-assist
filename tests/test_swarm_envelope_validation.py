"""Hermetic contract tests for the pure event-envelope gate in ``swarm_core``.

``validate_event_envelope`` is a dependency-free validator: it neither reads a
database nor opens a socket. Every fixture below is an in-memory dict, so these
tests run offline with no service container and no live-state access. There was
no direct test for this helper before this file.
"""

from __future__ import annotations

import pytest

from assistx.swarm_core import EventValidationError, validate_event_envelope


def _event(**overrides):
    event = {
        "event_id": "evt-1",
        "event_type": "task.created",
        "source_repo": "auto-assist",
        "source_service": "api",
        "node_id": "node-a",
        "occurred_at": "2026-11-30T00:00:00Z",
        "idempotency_key": "idem-1",
        "schema_version": "2026-06-08.v1",
        "subject": {"kind": "Task", "id": "task-1"},
        "payload": {"note": "in-memory"},
        "artifact_refs": [],
        "privacy": {
            "pii": False,
            "privacy_class": "internal",
            "retention_class": "short",
        },
    }
    event.update(overrides)
    return event


def _rejects(event, fragment):
    with pytest.raises(EventValidationError) as excinfo:
        validate_event_envelope(event)
    assert fragment in str(excinfo.value)


def test_valid_envelope_is_returned_unchanged():
    event = _event()
    assert validate_event_envelope(event) is event


def test_optional_metadata_object_is_accepted():
    event = _event(metadata={"origin": "unit-test"})
    assert validate_event_envelope(event) is event


@pytest.mark.parametrize(
    "field",
    [
        "event_id",
        "event_type",
        "source_repo",
        "source_service",
        "node_id",
        "occurred_at",
        "idempotency_key",
        "schema_version",
        "subject",
        "payload",
        "artifact_refs",
        "privacy",
    ],
)
def test_every_required_field_is_enforced(field):
    event = _event()
    event.pop(field)
    _rejects(event, "Missing required event fields: " + field)


@pytest.mark.parametrize("field", ["event_id", "node_id", "schema_version"])
def test_empty_required_scalar_is_rejected(field):
    event = _event(**{field: ""})
    _rejects(event, "Missing required event fields: " + field)


@pytest.mark.parametrize("version", ["1.0", "2026-06-08.v1"])
def test_supported_schema_versions_are_accepted(version):
    assert validate_event_envelope(_event(schema_version=version))


@pytest.mark.parametrize("version", ["9", "2026-06-08.v2", "2026-06-08.V1"])
def test_unsupported_schema_version_is_rejected(version):
    _rejects(_event(schema_version=version), "Unsupported schema_version")


@pytest.mark.parametrize("subject", ["task-1", {}, {"kind": "Task"}, {"id": "task-1"}])
def test_subject_must_have_kind_and_id(subject):
    _rejects(_event(subject=subject), "subject.kind and subject.id are required")


def test_payload_must_be_an_object():
    _rejects(_event(payload=["not", "a", "map"]), "payload must be an object")


def test_artifact_refs_must_be_a_list():
    _rejects(_event(artifact_refs={"ref": "a"}), "artifact_refs must be a list")


def test_metadata_when_present_must_be_an_object():
    _rejects(_event(metadata=None), "metadata must be an object")
    _rejects(_event(metadata="note"), "metadata must be an object")


def test_privacy_must_be_an_object():
    _rejects(_event(privacy="none"), "privacy must be an object")
    _rejects(_event(privacy=[]), "privacy must be an object")


@pytest.mark.parametrize("field", ["pii", "privacy_class", "retention_class"])
def test_privacy_classification_fields_are_required(field):
    event = _event()
    event["privacy"] = dict(event["privacy"])
    event["privacy"].pop(field)
    _rejects(event, "privacy." + field + " is required")
