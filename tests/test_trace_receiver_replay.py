import copy
import uuid
from unittest.mock import MagicMock
import pytest
from fastapi import HTTPException
from assistx import swarm_core as core, swarm_routes as routes
from assistx.contracts.event_envelope import EventEnvelope

def body(**kw):
    d=dict(event_id="event-fixture",event_type="router.route_decision",source_repo="auto-router",
        source_service="router",node_id="fixture-node",occurred_at="2026-05-26T18:00:00-04:00",
        idempotency_key="fixture-key",schema_version="1.0",subject={"kind":"route","id":"route-a"},
        payload={"task_id":"task-a","route_id":"route-a"},privacy={"pii":False,"privacy_class":"private","retention_class":"keep"},
        correlation_id=str(uuid.uuid4()),links=[{"rel":"FOR_TASK","target_type":"Task","target_id":"task-a"}])
    return routes.EventEnvelopeIn(**dict(d,**kw))

def envelope(b):
    return EventEnvelope.model_validate(dict(schema_version=b.schema_version,source_repo=b.source_repo,
        event_type=b.event_type,correlation_id=b.correlation_id,payload=b.payload,links=b.links,ts=b.occurred_at))

def test_stable_distinct_identity():
    assert core.trace_event_identity("a", "test")==core.trace_event_identity("a", "test")
    assert core.trace_event_identity("a", "test")!=core.trace_event_identity("b", "test")
    with pytest.raises(core.EventValidationError):core.trace_event_identity(" ", "test")

def test_original_occurrence_timezone():
    assert core.trace_occurrence_ms("2026-05-26T18:00:00-04:00")==core.trace_occurrence_ms("2026-05-26T22:00:00Z")
    for invalid in ("not-time","2026-05-26T18:00:00"):
        with pytest.raises(core.EventValidationError):core.trace_occurrence_ms(invalid)

def test_route_and_envelope_share_identity_and_fields(monkeypatch):
    b=body();calls=[]
    monkeypatch.setattr(core,"record_trace_event",lambda *a,**kw:calls.append(kw) or "same")
    core.record_route_decision_trace(None,b.model_dump(),b.payload)
    core.record_trace_from_envelope(None,envelope(b),source_event_id=b.event_id)
    assert calls[0]==calls[1]
    assert calls[0]["occurred_at_ms"]==core.trace_occurrence_ms(b.occurred_at)

def test_create_only_timestamp_and_replay(monkeypatch):
    n=MagicMock();session=n._session.return_value.__enter__.return_value.begin_transaction.return_value.__enter__.return_value
    session.run.return_value.single.return_value={"source_event_id":"event-a","correlation_id":"group","event_type":"fixture","source":"test","payload_json":"{}","ts_ms":1234}
    monkeypatch.setattr(core,"_has_apoc",lambda _:False)
    monkeypatch.setattr(core,"_update_trace_state_inline",lambda *_:None)
    kw=dict(correlation_id="group",event_type="fixture",source="test",source_event_id="event-a",occurred_at_ms=1234)
    a=core.record_trace_event(n,**kw);b=core.record_trace_event(n,**kw)
    assert a==b
    queries=[x.args for x in session.run.call_args_list if "MERGE (t:TraceEvent" in x.args[0]]
    assert len(queries)==2 and queries[0][1]==queries[1][1]
    assert "ON CREATE SET" in queries[0][0] and "t.ts_ms=coalesce" in queries[0][0]
    assert queries[0][1]["occurred_at_ms"]==1234

def test_legacy_direct_calls_still_distinct(monkeypatch):
    n=MagicMock();monkeypatch.setattr(core,"_has_apoc",lambda _:False);monkeypatch.setattr(core,"_update_trace_state_inline",lambda *_:None)
    kw=dict(correlation_id="group",event_type="fixture",source="test")
    assert core.record_trace_event(n,**kw)!=core.record_trace_event(n,**kw)

def test_invalid_link_no_database_mutation():
    n=MagicMock()
    with pytest.raises(core.EventValidationError):
        core.record_trace_event(n,correlation_id="g",event_type="fixture",source="test",links=[{"target_type":"Task) MATCH (n","rel":"FOR_TASK","target_id":"x"}])
    n._session.assert_not_called()

def test_replay_repairs_trace_after_acceptance(monkeypatch):
    n=MagicMock();b=body();seen=[]
    monkeypatch.setattr(routes,"_neo",lambda:n)
    results=iter([{"accepted":True,"event_id":b.event_id,"deduped":False},{"accepted":True,"event_id":b.event_id,"deduped":True}])
    monkeypatch.setattr(routes,"record_event",lambda *a:next(results))
    def project(neo,e,**kw):
        seen.append((e.ts,kw["source_event_id"]))
        if len(seen)==1:raise RuntimeError("simulated interruption")
    monkeypatch.setattr(routes,"record_trace_from_envelope",project)
    with pytest.raises(HTTPException) as err:routes.api_events(b,user="test")
    assert err.value.status_code==503
    assert routes.api_events(b,user="test")["deduped"] is True
    assert seen[0]==seen[1] and n.close.call_count==2

def test_conflict_never_projects(monkeypatch):
    n=MagicMock();monkeypatch.setattr(routes,"_neo",lambda:n)
    def reject(*a):raise core.EventConflictError("conflict")
    monkeypatch.setattr(routes,"record_event",reject)
    proj=MagicMock();monkeypatch.setattr(routes,"record_trace_from_envelope",proj)
    with pytest.raises(HTTPException) as err:routes.api_events(body(),user="test")
    assert err.value.status_code==409;proj.assert_not_called()

@pytest.mark.parametrize("change",[
    {"occurred_at":"2026-05-26T18:00:00"},
    {"event_id":" "},
    {"links":[{"rel":"FOR_TASK)","target_type":"Task","target_id":"x"}]},
])
def test_invalid_envelope_before_neo(monkeypatch,change):
    neo=MagicMock();monkeypatch.setattr(routes,"_neo",neo)
    with pytest.raises(HTTPException) as err:routes.api_events(body(**change),user="test")
    assert err.value.status_code==422;neo.assert_not_called()
