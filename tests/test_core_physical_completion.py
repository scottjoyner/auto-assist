import json
import pytest
from assistx import model_specific_graph_journal as journal

CID="agentloop:"+"a"*64
MODEL="fixture-instance"
USAGE={"prompt_tokens":8,"completion_tokens":2,"total_tokens":10}


def evidence():
    return dict(schema_version=1,source="witnessed_physical_completion",hardware_attested=False,
        physical_execution_id="b"*32,correlation_id=CID,round=1,raw_response_sha256="c"*64,
        payload_sha256="d"*64,witness_generation=3,witness_root_sha256="e"*64,
        node_id="node",runtime_instance_id="runtime",model_instance_id=MODEL,provider_model="provider",
        artifact_fingerprint="artifact",usage=USAGE,usage_source="provider_reported")


def test_graph_physical_receipt_is_distinct_and_metadata_only(monkeypatch):
    writes=[]
    monkeypatch.setattr(journal,"_write",lambda factory,query,params,expected:writes.append(params))
    identity=dict(correlation_id=CID,profile="inkling",model_handle=MODEL,task_id="task",
                  claim_id="claim",agent_id="agent",projection_generation=1)
    emit=journal.reserve_graph_journal(lambda:None,identity)
    base=dict(correlation_id=CID,profile="inkling",model_handle=MODEL,round=1,
              stage="inference_completed",**USAGE,usage_source="provider_reported")
    for invalid in [{"physical_execution_id":"bad"},{"router_request_id":"injected"},
                    {"hardware_attested":True},{"round":2},{"witness_generation":True},
                    {"usage":{"prompt_tokens":7,"completion_tokens":3,"total_tokens":10}}]:
        with pytest.raises(ValueError):
            emit({**base,"physical_completion_evidence":{**evidence(),**invalid}})
    assert len(writes)==1
    emit({**base,"physical_completion_evidence":evidence(),"payload":"private"})
    assert json.loads(writes[-1]["physical_completion"])==evidence()
    assert writes[-1]["physical_execution_id"]=="b"*32
    assert "private" not in str(writes)
    with pytest.raises(ValueError):
        emit({**base,"round":2,"physical_completion_evidence":{**evidence(),"round":2}})
    assert len(writes)==2
