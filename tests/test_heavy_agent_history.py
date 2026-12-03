import sqlite3
from dataclasses import replace
import pytest
from assistx.heavy_agent_history import Event,History,route_order

NOW=1700000000000
A="a"*64
B="b"*64

@pytest.fixture
def private(tmp_path):
    p=tmp_path/"history";p.mkdir(mode=0o700);return p

def event(i,profile=A,phase="task",outcome="verified",tokens=100):
    return Event("event-"+str(i),profile,"engineering",phase,outcome,tokens,1000,NOW)

def add(h,e):h.record(e,now_ms=NOW)
def report(h,p=A):return h.summary(p,"engineering",now_ms=NOW)
def test_restart_and_receipt_replay(private):
    with History(private) as h:add(h,event(1))
    with History(private) as h:
        assert report(h)["task_samples"]==1
        with pytest.raises(sqlite3.IntegrityError):add(h,event(1))
        assert report(h)["task_samples"]==1
def test_separate_quality_and_infrastructure(private):
    with History(private) as h:
        add(h,event(1))
        add(h,event(2,outcome="rejected"))
        add(h,event(3,phase="proposal",outcome="accepted"))
        add(h,event(4,phase="infrastructure",outcome="transport_unresolved",tokens=0))
        r=report(h)
        assert r["task_verification_rate"]==.5 and r["proposal_acceptance"]==1
        assert r["infrastructure_failures"]==1 and r["task_tokens_per_verified"]==200
def test_profile_and_class_isolation(private):
    with History(private) as h:
        add(h,event(1,B))
        add(h,replace(event(2),task_class="research"))
        assert report(h)["task_samples"]==0
def test_old_events_excluded(private):
    with History(private) as h:
        add(h,event(1))
        assert h.summary(A,"engineering",window_ms=10,now_ms=NOW+11)["task_samples"]==0
def test_cold_start_preserves_qualified_order(private):
    with History(private) as h:
        add(h,event(1,B))
        assert route_order([A,B],h,"engineering",now_ms=NOW)==(A,B)
def test_accuracy_then_efficiency(private):
    with History(private) as h:
        for i in range(20):
            add(h,event(i,A,outcome="rejected" if i==0 else "verified",tokens=10))
            add(h,event(i+20,B,tokens=1000))
        assert route_order([A,B],h,"engineering",now_ms=NOW)==(B,A)
        assert route_order([A],h,"engineering",now_ms=NOW)==(A,)
@pytest.mark.parametrize("change",[{"profile_sha256":"fake"},{"phase":"task","outcome":"accepted"},
    {"tokens":-1},{"tokens":0},{"observed_at_ms":NOW+1}])
def test_invalid_events(private,change):
    with History(private) as h:
        with pytest.raises(ValueError):add(h,replace(event(1),**change))
def test_private_directory(private):
    private.chmod(0o755)
    with pytest.raises(ValueError):History(private)
