import time
import pytest
from assistx.heavy_agent_continuity import DurableRecovery
from assistx.heavy_agent_recovery import Step,Outcome
from assistx.heavy_agent_task_contract import Contract,Requirement,Observation
from assistx.heavy_agent_progress import Action,run

C=Contract("Inspect repo and test exact candidate",(
    Requirement("inspect","read","repo","revision","sha-A"),
    Requirement("test","test","repo","exact-head","sha-A:pass"),
))
S=(Step("inspect"),Step("test",("inspect",)))
A=(Action("inspect","inspect","read","Inspect pinned revision"),
   Action("test","test","test","Run exact-head tests"),
   Action("correct","test","test","Run approved corrected test procedure"))
@pytest.fixture
def journal(tmp_path):
    p=tmp_path/"state";p.mkdir(mode=0o700)
    with DurableRecovery(p,C,S) as d: yield d

def choose(payload,deadline):
    return '{"action":"'+next(iter(payload["actions"]))+'"}'
def execute(action,attempt,deadline):
    return Outcome(attempt,"r-"+attempt.attempt_id,"verified",True)
def observe(c,deadline):
    now=int(time.time()*1000)
    return [Observation(c.fingerprint,r.requirement_id,r.target,r.check_id,
        "check-"+r.requirement_id,now,"pass",r.expected) for r in c.requirements],None
def test_end_to_end(journal):
    r=run(journal,A,choose,execute,observe)
    assert r["status"]=="verified" and r["decisions"]==2
    assert not r["admission_granted"]

@pytest.mark.parametrize("proposal",['{"action":"final"}','{"action":"test"}',
    '{"action":"inspect","command":"extra"}','{"action":"made-up"}'])
def test_premature_final_wrong_dependency_or_extra_args(journal,proposal):
    def forbidden(*args):pytest.fail("must not execute")
    r=run(journal,A,lambda *args:proposal,forbidden,observe)
    assert r["reason"]=="no_productive_action" and r["rejected_proposals"]==3
    assert r["ledger"]["attempts"]==0

def test_wrong_revision_fails_completion(journal):
    def bad(c,d):
        from dataclasses import replace
        obs,audit=observe(c,d)
        return [obs[0],replace(obs[1],observed="sha-B:pass")],audit
    assert run(journal,A,choose,execute,bad)["reason"]=="completion_evidence_failed"

def test_unknown_effect_fenced(journal):
    def lost(*args):raise TimeoutError
    r=run(journal,A,choose,lost,observe)
    assert r["reason"]=="execution_requires_reconciliation"
    assert r["ledger"]["states"]["inspect"]=="reconcile"
    assert r["ledger"]["attempts"]==1

def test_known_failure_then_correction(journal):
    def select(payload,d):
        if payload["states"]["inspect"]=="pending":return '{"action":"inspect"}'
        if payload["states"]["test"]=="retry":return '{"action":"correct"}'
        return '{"action":"test"}'
    def work(a,t,d):
        return Outcome(t,"r-"+t.attempt_id,
            "failed_no_effect" if a.action_id=="test" else "verified",True)
    r=run(journal,A,select,work,observe)
    assert r["status"]=="verified" and r["ledger"]["attempts"]==3

def test_duplicate_action_does_not_repeat(journal):
    def work(a,t,d):return Outcome(t,"r-"+t.attempt_id,"failed_no_effect",True)
    r=run(journal,A,choose,work,observe)
    assert r["ledger"]["attempts"]==1 and r["status"]=="hold"
def test_no_approved_action(journal):
    assert run(journal,(),choose,execute,observe)["reason"]=="no_approved_action"
