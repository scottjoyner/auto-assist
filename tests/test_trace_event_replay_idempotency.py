from datetime import datetime, timezone
import uuid

import pytest
from pydantic import ValidationError

from assistx.contracts.event_envelope import EVENT_LINK_TARGETS, EventEnvelope, EventLink
from assistx.swarm_core import EventValidationError, record_trace_event, record_trace_from_envelope


def _envelope(ts):
    return EventEnvelope.model_validate({
        "schema_version": "2026-06-08.v1",
        "source_repo": "auto-router",
        "event_type": "router.execution_stage.completed",
        "correlation_id": str(uuid.uuid4()),
        "ts": ts.isoformat(),
        "payload": {"model": "synthetic-model", "output_tokens": 17},
        "links": [{
            "rel": "FOR_TASK",
            "target_type": "Task",
            "target_id": "synthetic-task-1",
        }],
    })


def test_trace_replay_merges_one_event_and_preserves_original_timestamp(seeded_neo4j):
    occurred_at = datetime(2026, 12, 4, 19, 53, 57, tzinfo=timezone.utc)
    envelope = _envelope(occurred_at)

    first = record_trace_from_envelope(
        seeded_neo4j, envelope, source_event_id="synthetic-event-1"
    )
    with seeded_neo4j._session() as session:
        before = session.run(
            """
            MATCH (t:TraceEvent {event_id:$event_id})
            RETURN count(t) AS count, min(t.ts_ms) AS ts_ms,
                   min(t.created_at_ts) AS created_at_ts
            """,
            {"event_id": first},
        ).single()

    second = record_trace_from_envelope(
        seeded_neo4j, envelope, source_event_id="synthetic-event-1"
    )
    with seeded_neo4j._session() as session:
        after = session.run(
            """
            MATCH (t:TraceEvent {event_id:$event_id})
            RETURN count(t) AS count, min(t.ts_ms) AS ts_ms,
                   min(t.created_at_ts) AS created_at_ts
            """,
            {"event_id": second},
        ).single()

    assert first == second
    assert before["count"] == after["count"] == 1
    assert before["ts_ms"] == after["ts_ms"] == int(occurred_at.timestamp() * 1000)
    assert before["created_at_ts"] == after["created_at_ts"]


def test_same_source_event_id_is_namespaced_by_source(seeded_neo4j):
    envelope = _envelope(datetime(2026, 12, 4, tzinfo=timezone.utc))
    first = record_trace_from_envelope(
        seeded_neo4j, envelope, source="auto-router", source_event_id="shared-id"
    )
    second = record_trace_from_envelope(
        seeded_neo4j, envelope, source="auto-assign", source_event_id="shared-id"
    )
    assert first != second


def test_event_link_contract_allows_known_pairs_and_rejects_cypher_identifiers():
    for rel, targets in EVENT_LINK_TARGETS.items():
        for target in targets:
            assert EventLink(rel=rel, target_type=target, target_id="synthetic-target")
    with pytest.raises(ValidationError):
        EventLink(
            rel="FOR_TASK) DETACH DELETE n //",
            target_type="Task",
            target_id="synthetic-target",
        )
    with pytest.raises(ValidationError):
        EventLink(rel="FOR_TASK", target_type="RouteDecision", target_id="synthetic-target")


def test_trace_writer_rejects_unapproved_dynamic_labels_before_database_access():
    class NeverOpenNeo4j:
        def _session(self):
            raise AssertionError("unapproved dynamic Cypher must be rejected before DB access")

    with pytest.raises(EventValidationError, match="unsupported trace link"):
        record_trace_event(
            NeverOpenNeo4j(),
            correlation_id=str(uuid.uuid4()),
            event_type="router.synthetic",
            source="synthetic-test",
            links=[{
                "rel": "FOR_TASK) DETACH DELETE n //",
                "target_type": "Task",
                "target_id": "synthetic-target",
            }],
        )
