import json
import pytest
from assistx import mobile_trace_projection as traces
from assistx import execution_receipt_selection as selection
from assistx import model_specific_graph_journal as journal

CID="agentloop:"+"a"*64
ACCOUNT="tailscale:"+"b"*24
MODEL="fixture-instance"
USAGE={"prompt_tokens":8,"completion_tokens":2,"total_tokens":10}

def evidence():
    return dict(schema_version=1,source="witnessed_physical_completion",hardware_attested=False,
        physical_execution_id="b"*32,correlation_id=CID,round=1,raw_response_sha256="c"*64,
        payload_sha256="d"*64,witness_generation=3,witness_root_sha256="e"*64,
        node_id="node",runtime_instance_id="runtime",model_instance_id=MODEL,provider_model="provider",
        artifact_fingerprint="artifact",usage=USAGE,usage_source="provider_reported")

def encode(e):
    return json.dumps(e,sort_keys=True,separators=(",",":"),ensure_ascii=True)

def rows():
    base=dict(lane="specialist",selected_id=CID,event_correlation_id=CID,source="model_specific_agent_loop",
              agent_profile="inkling",agent_round=1,model_handle=MODEL)
    return [{**base,"ts_ms":1,"event_type":"agentloop.inference.started"},
            {**base,"ts_ms":2,"event_type":"agentloop.inference.received",**USAGE,"usage_source":"provider_reported",
             "physical_completion_json":encode(evidence()),"physical_completion_present":True,
             "physical_execution_id":evidence()["physical_execution_id"],"payload":"PRIVATE"}]

def test_physical_projection_is_separate_and_not_counted_in_router_subtotal():
    records=rows()
    events=traces.project_events(records,CID)
    loop=events[1]["agent_loop"]
    assert loop["physical_completion_evidence"]==evidence()
    assert "completion_evidence" not in loop and "PRIVATE" not in str(events)
    result=selection.reconcile_rows(ACCOUNT,[],[CID],records)
    assert result["completion_observations"]==1 and result["unattributed_observations"]==1
    assert result["counted_executions"]==0 and result["total_tokens"] is None

def test_physical_projection_withholds_corruption_and_dual_namespace():
    for changed in [
        {"physical_completion_json":"bad"},
        {"physical_execution_id":"x"},
        {"physical_completion_json":encode({**evidence(),"hardware_attested":True})},
        {"physical_completion_json":encode({**evidence(),"round":2})},
        {"physical_completion_json":encode({**evidence(),"router_request_id":"injected"})},
        {"physical_completion_json":encode({**evidence(),"usage":{"prompt_tokens":7,"completion_tokens":3,"total_tokens":10}})},
        {"router_request_id":"12345678-1234-4234-8234-123456789abc"}]:
        records=rows();records[1].update(changed)
        assert "physical_completion_evidence" not in traces.project_events(records,CID)[1]["agent_loop"]
        with pytest.raises(ValueError):
            selection.reconcile_rows(ACCOUNT,[],[CID],records)
    records=rows()
    records.append({**records[-1],"ts_ms":3})
    assert all("physical_completion_evidence" not in event["agent_loop"] for event in traces.project_events(records,CID))
    with pytest.raises(ValueError):
        selection.reconcile_rows(ACCOUNT,[],[CID],records)

def test_journal_rejects_dual_namespace_and_persists_physical_identity(monkeypatch):
    writes=[]
    monkeypatch.setattr(journal,"_write",lambda factory,query,params,expected:writes.append(params))
    identity=dict(correlation_id=CID,profile="inkling",model_handle=MODEL,task_id="task",
                  claim_id="claim",agent_id="agent",projection_generation=1)
    emit=journal.reserve_graph_journal(lambda:None,identity)
    event=dict(correlation_id=CID,profile="inkling",model_handle=MODEL,round=1,
               stage="inference_completed",**USAGE,usage_source="provider_reported",
               physical_completion_evidence=evidence())
    # A valid physical receipt with an invalid router receipt must still fail.
    with pytest.raises(ValueError):
        emit({**event,"completion_evidence":{}})
    emit(event)
    assert json.loads(writes[-1]["physical_completion"])==evidence()
    assert writes[-1]["router_request_id"] is None
    assert writes[-1]["physical_execution_id"]==evidence()["physical_execution_id"]
