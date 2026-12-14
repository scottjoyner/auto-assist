import pytest
from unittest.mock import MagicMock
from assistx import swarm_core as c
def setup():
 n=MagicMock();s=n._session.return_value.__enter__.return_value;t=s.begin_transaction.return_value.__enter__.return_value
 t.run.return_value.single.return_value={"source_event_id":"event-a","correlation_id":"group","event_type":"fixture","source":"test","payload_json":"{}","ts_ms":1234}
 return n,s,t
KW=dict(correlation_id="group",event_type="fixture",source="test",source_event_id="event-a",occurred_at_ms=1234,task_id="task-a")
def test_single_commit_and_lock_order():
 n,s,t=setup();c.record_trace_event(n,**KW)
 qs=[x.args[0] for x in t.run.call_args_list]
 assert len(qs)==5 and "MERGE (g:TraceGroup" in qs[0] and "MERGE (t:TraceEvent" in qs[1]
 assert "FOR_TASK" in qs[2] and "HAS_EVENT" in qs[3] and "ORDER BY t.ts_ms DESC, t.event_id DESC LIMIT 1" in qs[4]
 t.commit.assert_called_once();s.run.assert_not_called();s.begin_transaction.assert_called_once()
@pytest.mark.parametrize("step",[1,2,3,4,5])
def test_interruption_never_commits(step):
 n,s,t=setup();result=t.run.return_value;calls=[]
 def run(*a,**kw):
  calls.append(a)
  if len(calls)==step:raise RuntimeError("fixture interruption")
  return result
 t.run.side_effect=run
 with pytest.raises(RuntimeError):c.record_trace_event(n,**KW)
 t.commit.assert_not_called()
 assert s.begin_transaction.return_value.__exit__.call_args.args[0] is RuntimeError
@pytest.mark.parametrize("field,value",[("source_event_id","other"),("correlation_id","wrong"),("event_type","wrong"),("payload_json","different"),("ts_ms",99)])
def test_identity_conflict_no_commit(field,value):
 n,s,t=setup();t.run.return_value.single.return_value[field]=value
 with pytest.raises(c.EventConflictError):c.record_trace_event(n,**KW)
 t.commit.assert_not_called();assert t.run.call_count==2
