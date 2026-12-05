"""Recover terminal evidence using real disk, signed SQLite witness and attempt ledger."""
import pytest
from test_exact_loop_checkpoint import lab as checkpoint_lab
from test_mobile_physical_execution import host
from test_inference_attempt_recovery import recoverable
from test_inference_attempt_witness import anchored
from test_inference_dispatch_fence import lab
from assistx.closed_claim_attempt_census import read_closed_claim_census,reconcile_witnessed_terminals
from assistx.inference_attempt_ledger import AttemptDenied
from assistx.exact_loop_checkpoint import ExactCheckpointHold


def test_witnessed_terminal_reopens_without_prior_receipt(checkpoint_lab):
    fixture=checkpoint_lab
    fixture["begin"]()
    with pytest.raises(ExactCheckpointHold):
        fixture["reopen"]().recover_terminal_metadata()
    obs,receipt=fixture["finish"]()
    cp=fixture["reopen"]()
    row=cp.recover_terminal_metadata()
    assert row["execution_id"]==receipt.execution_id
    assert row["response_sha256"]==obs.response_sha256
    assert row["witness_root_sha256"]==receipt.witness_root_sha256
    assert "synthetic" not in str(row) or "response" not in row
    assert "response" not in row
    assert cp.witness.read(cp.identity_sha256)["sequence"]==2


def test_actual_closed_claim_exact_terminal_set(checkpoint_lab,recoverable):
    f=checkpoint_lab
    ledger,token,grant,_,witness,_=recoverable
    kwargs=dict(request_id=f["request_id"],model="local/model",input_tokens=10,
                output_tokens=10,dispatch=f["dispatch"])
    assert ledger.reserve(token,**kwargs)==1
    assert ledger.consume_dispatch(token,**kwargs)==1
    ledger.reserve(token,**{**kwargs,"request_id":"loop:"+"f"*64})
    ledger.revoke(grant)
    census=read_closed_claim_census(ledger,grant)
    f["begin"]()
    with pytest.raises(AttemptDenied):
        reconcile_witnessed_terminals(census,[f["reopen"]()])
    f["finish"]()
    cp=f["reopen"]()
    rows=reconcile_witnessed_terminals(census,[cp])
    assert len(rows)==1 and rows[0]["request_id"]==f["request_id"]
    for bad in ([],[cp,cp]):
        with pytest.raises(AttemptDenied):
            reconcile_witnessed_terminals(census,bad)
    assert witness.generation==4
    (cp.root/"response.bin").write_bytes(b"tampered")
    with pytest.raises(AttemptDenied):
        reconcile_witnessed_terminals(census,[cp])


@pytest.mark.parametrize("file",["intent.json","terminal.json","response.bin"])
def test_recovery_rejects_modified_evidence(checkpoint_lab,file):
    f=checkpoint_lab
    f["begin"]()
    f["finish"]()
    (f["cp"].root/file).write_bytes(b"tampered")
    with pytest.raises(ExactCheckpointHold):
        f["reopen"]().recover_terminal_metadata()
