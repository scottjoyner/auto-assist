from concurrent.futures import ThreadPoolExecutor
import threading
from assistx.heavy_worker_supervisor import HeavyWorkerSupervisor,Worker
from test_heavy_task_queue import queue,evidence,ALLOW

def test_same_worker_cannot_claim_twice_or_after_hold(queue):
    a=queue.submit('a','1','task');b=queue.submit('b','1','task')
    with ThreadPoolExecutor(2) as p:
        claims=list(p.map(lambda _:queue.claim('w',authorize=ALLOW),range(2)))
    assert sum(c is not None for c in claims)==1
    c=next(c for c in claims if c is not None)
    queue.hold('w',c['task_id'],c['claim_token'],authorize=ALLOW)
    assert queue.claim('w',authorize=ALLOW) is None
    assert queue.claim('other',authorize=ALLOW) is not None
    assert queue.health()['unresolved_claims']==1

def test_supervised_two_worker_tick_and_no_overlapping_tick(queue):
    queue.submit('a','1','first');queue.submit('b','1','second')
    entered=threading.Barrier(3,timeout=3);release=threading.Event()
    def execute(owner,ident,query,remaining):
        entered.wait();assert release.wait(3);return evidence(ident,query)
    s=HeavyWorkerSupervisor(queue,[Worker('w1',execute),Worker('w2',execute)],
                            authorize_worker=ALLOW,authorize_owner=ALLOW,ready=lambda:True)
    with ThreadPoolExecutor(1) as p:
        future=p.submit(s.tick)
        try:
            entered.wait();assert s.tick()['status']=='busy'
        finally:release.set()
        r=future.result(timeout=5)
    assert r['outcomes']=={'completed':2}
    assert r['queue']['active']==0
    assert r['queue']['states']=={'completed':2}

def test_unready_supervisor_does_not_claim(queue):
    a=queue.submit('a','1','task')
    def execute(*_):raise AssertionError('must not dispatch')
    s=HeavyWorkerSupervisor(queue,[Worker('w',execute)],authorize_worker=ALLOW,authorize_owner=ALLOW,ready=lambda:False)
    assert s.tick()['outcomes']=={'unavailable':1}
    assert queue.get('a',a['task_id'])['status']=='queued'



def test_partial_and_blocked_results_are_reported_as_degraded(monkeypatch):
    import assistx.heavy_worker_supervisor as module

    class FakeQueue:
        def health(self):
            return {"unresolved_claims": 0}

    for state in ("partial", "blocked"):
        monkeypatch.setattr(module, "run_one", lambda *args, _state=state, **kwargs: {"status": _state})
        supervisor = HeavyWorkerSupervisor(
            FakeQueue(), [Worker("w", lambda *_: None)],
            authorize_worker=ALLOW, authorize_owner=ALLOW, ready=lambda: True,
        )
        assert supervisor.tick()["status"] == "hold"


def test_supervisor_holds_when_queue_has_unresolved_claims(monkeypatch):
    import assistx.heavy_worker_supervisor as module

    class FakeQueue:
        def health(self):
            return {"unresolved_claims": 1}

    monkeypatch.setattr(module, "run_one", lambda *args, **kwargs: None)
    supervisor = HeavyWorkerSupervisor(
        FakeQueue(), [Worker("w", lambda *_: None)],
        authorize_worker=ALLOW, authorize_owner=ALLOW, ready=lambda: True,
    )
    assert supervisor.tick()["status"] == "hold"
