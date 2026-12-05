"""Host-local custody qualification: real file locks and SQLite, no GPU."""
import os
import fcntl
import sqlite3
import pytest
from assistx.closed_claim_local_custody import observe_local_custody,CustodyCensusHold
from test_mobile_physical_execution import host,make_effect,terminal_for,RESPONSE


def observe(host,**changes):
    ledger,lease,root=host
    return observe_local_custody(ledger,root,task_id=lease.task_id,claim_id=lease.claim_id,
        **{**dict(verify_closed_grant=lambda *_:True,verify_runtime_quiescence=lambda *_:True),**changes})


def test_successful_terminal_then_read_only_custody(host):
    ledger,lease,root=host
    effect,_,_=make_effect(host)
    effect.begin_effect()
    effect.finish(terminal_for(effect,RESPONSE),RESPONSE)
    before=ledger.path.read_bytes()
    names=set(root.iterdir())
    result=observe(host)
    assert result.runtime_id==ledger.runtime_id and result.generation==ledger.generation
    assert result.slots==((0,lease.epoch,False),)
    assert ledger.path.read_bytes()==before and set(root.iterdir())==names
    assert lease.token not in repr(result)


def test_live_or_expired_occupied_slot_holds(host):
    ledger,lease,root=host
    with pytest.raises(CustodyCensusHold):observe(host)
    with sqlite3.connect(ledger.path) as db:
        db.execute("UPDATE resource_slot SET lease_expires_at_ms=1")
    with pytest.raises(CustodyCensusHold):observe(host)


def test_abandoned_marker_or_busy_flock_holds(host):
    effect,_,_=make_effect(host)
    effect.begin_effect()
    effect.finish(terminal_for(effect,RESPONSE),RESPONSE)
    lock=host[2]/effect.lock_name
    with lock.open("rb") as f:
        fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
        with pytest.raises(CustodyCensusHold):observe(host)
    marker=host[2]/effect.marker_name
    marker.write_bytes(b"unresolved")
    with pytest.raises(CustodyCensusHold):observe(host)
    assert marker.read_bytes()==b"unresolved"


def test_missing_lock_after_use_or_symlink_holds(host):
    effect,_,_=make_effect(host)
    effect.begin_effect()
    effect.finish(terminal_for(effect,RESPONSE),RESPONSE)
    lock=host[2]/effect.lock_name
    lock.unlink()
    with pytest.raises(CustodyCensusHold):observe(host)
    lock.symlink_to(host[0].path)
    with pytest.raises(CustodyCensusHold):observe(host)


def test_independent_evidence_and_second_closed_check_required(host):
    effect,_,_=make_effect(host)
    effect.begin_effect()
    effect.finish(terminal_for(effect,RESPONSE),RESPONSE)
    for key in ("verify_closed_grant","verify_runtime_quiescence"):
        for val in (False,1,None):
            with pytest.raises(CustodyCensusHold):observe(host,**{key:lambda *_:val})
    responses=iter([True,False])
    with pytest.raises(CustodyCensusHold):
        observe(host,verify_closed_grant=lambda *_:next(responses))


def test_runtime_observation_cannot_hide_new_marker(host):
    effect,_,_=make_effect(host)
    effect.begin_effect()
    effect.finish(terminal_for(effect,RESPONSE),RESPONSE)
    def changed(*_):
        (host[2]/effect.marker_name).write_bytes(b"new")
        return True
    with pytest.raises(CustodyCensusHold):observe(host,verify_runtime_quiescence=changed)
