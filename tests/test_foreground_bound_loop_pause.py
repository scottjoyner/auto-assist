from types import SimpleNamespace
from assistx.foreground_bound_loop_pause import request_targeted_foreground_pause
from assistx.execution_control import ExecutionControlPlane
from test_execution_control import Neo

def decision(**changes):
    return SimpleNamespace(**{**dict(projection_generation=1,total_slots=2,active_tasks=2,priority_ready=1),**changes})

ROW=dict(foreground_id="front",task_id="back",claim_id="claim",agent_id="agent",cid="agentloop:"+"a"*64,owner_issuer="fixture",owner_subject="owner")

def test_only_saturated_explicit_foreground_pressure_can_request():
    for kwargs in (dict(active_tasks=1),dict(priority_ready=0),dict(projection_generation=0),dict(total_slots=0)):
        neo=Neo()
        assert not request_targeted_foreground_pause(neo,decision(**kwargs))
        assert not neo.session.calls

def test_exact_target_claim_and_owner_rechecked_before_pause():
    neo=Neo(ROW,{"task_id":"back"})
    assert request_targeted_foreground_pause(neo,decision())
    select,_=neo.session.calls[0]
    write,params=neo.session.calls[1]
    assert "t.claimed_by=f.target_agent_id" in select
    assert "t.claim_id=$claim_id" in write and "g.agent_loop_claim=$claim_id" in write
    assert "f.owner_subject=$owner_subject" in write and "t.owner_subject=$owner_subject" in write
    assert "foreground_pause_request_id=f.id" in write
    assert "t.status='PAUSING'" in write
    assert "t.claim_id=null" not in write
    assert params["claim_id"]=="claim"

def test_disappearing_candidate_never_confirms_pause():
    assert not request_targeted_foreground_pause(Neo(None),decision())
    assert not request_targeted_foreground_pause(Neo(ROW,None),decision())

def test_legacy_checkpoint_and_timeout_do_not_clear_physical_hold():
    neo=Neo(None)
    assert not ExecutionControlPlane().checkpoint(neo,"back","agent","claim",checkpoint={},progress=0,
          estimated_remaining_seconds=None,pause=True)["checkpointed"]
    assert "NOT $pause OR t.foreground_pause_request_id IS NULL" in neo.session.calls[0][0]
    neo=Neo({"count":0})
    assert ExecutionControlPlane().reconcile(neo,now_ms=1000000)["timed_out"]==0
    assert "t.foreground_pause_request_id IS NULL" in neo.session.calls[0][0]
