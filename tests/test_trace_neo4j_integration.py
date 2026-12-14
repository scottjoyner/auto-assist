"""Run only with the repository's ephemeral Neo4j fixture."""
from concurrent.futures import ThreadPoolExecutor
import uuid
import pytest
from assistx.swarm_core import record_trace_event, EventConflictError

@pytest.mark.integration
def test_concurrent_replay_and_event_order(neo4j_client):
    group=str(uuid.uuid4())
    key="fixture-"+uuid.uuid4().hex
    task="fixture-"+uuid.uuid4().hex
    def submit(event_id,kind,ms):
        return record_trace_event(neo4j_client,correlation_id=group,
            event_type=kind,source="synthetic-test",source_event_id=event_id,
            occurred_at_ms=ms,task_id=task)
    with ThreadPoolExecutor(max_workers=4) as pool:
        ids=list(pool.map(lambda _:submit(key,"assignment.completed",2000),range(8)))
    assert len(set(ids))==1
    submit(key+"-older","assignment.claimed",1000)
    with neo4j_client._session() as session:
        row=session.run("""
            MATCH (g:TraceGroup {correlation_id:$group})-[:HAS_EVENT]->(t:TraceEvent)
            RETURN count(t) AS events, g.current_state AS state
        """,group=group).single()
        assert row["events"]==2 and row["state"]=="completed"
        row=session.run("""
            MATCH (t:TraceEvent {event_id:$id})-[:FOR_TASK]->(n:Task)
            RETURN count(n) AS links,t.ts_ms AS occurrence
        """,id=ids[0]).single()
        assert row["links"]==1 and row["occurrence"]==2000
    with pytest.raises(EventConflictError):
        submit(key,"assignment.failed",3000)
    with neo4j_client._session() as session:
        row=session.run("MATCH (t:TraceEvent {event_id:$id}) RETURN t.event_type AS kind,t.ts_ms AS occurrence",id=ids[0]).single()
        assert row["kind"]=="assignment.completed" and row["occurrence"]==2000
