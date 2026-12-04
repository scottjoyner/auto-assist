from dataclasses import replace
import time
import pytest
from assistx.heavy_agent_resume import Plan,ResumeRegistry,ResumeHold
from assistx.heavy_agent_task_contract import Contract,Requirement,Observation
from assistx.heavy_agent_recovery import Step,Outcome
from assistx.heavy_agent_continuity import DurableRecovery
from assistx.heavy_agent_progress import Action

C=Contract("Inspect and test exact revision; never deploy.",(
    Requirement("inspect","read","repo","head","sha-A"),
    Requirement("test","test","repo","tests","sha-A:pass"),
))
P=Plan(C,(Step("inspect"),Step("test",("inspect",))),
       (Action("inspect","inspect","read","Inspect"),Action("test","test","test","Test")),{})

@pytest.fixture
def root(tmp_path):
    p=tmp_path/"registry";p.mkdir(mode=0o700)
    task=p/"task1";task.mkdir(mode=0o700)
    with DurableRecovery(task,P.contract,P.steps):pass
    return p

def choose(payload,deadline):
    assert payload["request"]==C.request
    return '{"action":"'+next(iter(payload["actions"]))+'"}'
def allow(*args):return True
def observe(c,d):
    now=int(time.time()*1000)
    return [Observation(c.fingerprint,r.requirement_id,r.target,r.check_id,
            "o-"+r.requirement_id,now,"pass",r.expected) for r in c.requirements],None
def invoke(r,seen,*,principal="owner",conversation="chat1",message="Continué",plan=P,auth=allow,**limits):
    def execute(a,t,d):
        seen.append(a.action_id)
        return Outcome(t,"r-"+t.attempt_id,"verified",True)
    return r.resume(principal,conversation,message,lambda _:plan,auth,choose,execute,observe,**limits)
def test_resume_after_restart_only_remaining_work(root):
    seen=[]
    with ResumeRegistry(root) as r:
        r.bind("owner","chat1","task1",P)
        first=invoke(r,seen,max_decisions=1)
        assert first["status"]=="hold" and seen==["inspect"]
    with ResumeRegistry(root) as r:
        result=invoke(r,seen)
        assert result["status"]=="verified" and seen==["inspect","test"]
        with pytest.raises(ResumeHold,match="no active"):invoke(r,seen)
def test_cross_principal_and_conversation_isolation(root):
    with ResumeRegistry(root) as r:
        r.bind("owner","chat1","task1",P)
        for kw in ({"principal":"other"},{"conversation":"other"}):
            with pytest.raises(ResumeHold,match="no active"):invoke(r,[],**kw)
def test_changed_plan_and_authority(root):
    with ResumeRegistry(root) as r:
        r.bind("owner","chat1","task1",P)
        changed=replace(P,actions=(replace(P.actions[0],description="Different"),P.actions[1]))
        with pytest.raises(ResumeHold,match="plan changed"):invoke(r,[],plan=changed)
        with pytest.raises(ResumeHold,match="authorization"):invoke(r,[],auth=lambda *_:False)
def test_no_implicit_contract_change(root):
    with ResumeRegistry(root) as r:
        r.bind("owner","chat1","task1",P)
        with pytest.raises(ResumeHold,match="standalone"):invoke(r,[],message="Continue and deploy")
        with pytest.raises(ResumeHold,match="active task"):r.bind("owner","chat1","task1",P)
def test_missing_journal_never_recreated(root):
    with ResumeRegistry(root) as r:r.bind("owner","chat1","task1",P)
    (root/"task1"/"task.sqlite3").unlink()
    with ResumeRegistry(root) as r:
        with pytest.raises(ResumeHold,match="journal missing"):invoke(r,[])
        assert not (root/"task1"/"task.sqlite3").exists()
def test_restart_with_ambiguous_effect(root):
    with ResumeRegistry(root) as r:
        r.bind("owner","chat1","task1",P)
    with DurableRecovery(root/"task1",P.contract,P.steps) as d:
        d.begin("inspect","a"*64)
    seen=[]
    with ResumeRegistry(root) as r:
        result=invoke(r,seen)
    assert not seen and result["status"]=="hold"
    assert result["ledger"]["states"]["inspect"]=="reconcile"

def test_empty_replacement_never_replays(root):
    seen=[]
    with ResumeRegistry(root) as r:
        r.bind("owner","chat1","task1",P)
        invoke(r,seen,max_decisions=1)
    path=root/"task1"/"task.sqlite3"
    path.unlink()
    path.touch(mode=0o600)
    with ResumeRegistry(root) as r:
        with pytest.raises(ResumeHold,match="journal identity"):
            invoke(r,seen)
    assert seen==["inspect"] and path.stat().st_size==0

def test_fresh_valid_replacement_never_replays(root):
    seen=[]
    with ResumeRegistry(root) as r:
        r.bind("owner","chat1","task1",P)
        invoke(r,seen,max_decisions=1)
    path=root/"task1"/"task.sqlite3"
    path.unlink()
    with DurableRecovery(root/"task1",P.contract,P.steps):pass
    with ResumeRegistry(root) as r:
        with pytest.raises(ResumeHold,match="journal identity"):
            invoke(r,seen)
    assert seen==["inspect"]

def test_copied_journal_different_inode_rejected(root):
    import shutil
    with ResumeRegistry(root) as r:r.bind("owner","chat1","task1",P)
    path=root/"task1"/"task.sqlite3"
    original=path.with_suffix(".original")
    path.rename(original)
    shutil.copy2(original,path)
    with ResumeRegistry(root) as r:
        with pytest.raises(ResumeHold,match="journal identity"):invoke(r,[])

def test_legacy_binding_cannot_resume(root):
    with ResumeRegistry(root) as r:
        r.bind("owner","chat1","task1",P)
        r.db.execute("UPDATE binding SET journal_id=NULL")
        with pytest.raises(ResumeHold,match="legacy journal"):invoke(r,[])

def test_revocation_before_completion_does_not_publish(root):
    seen=[]
    with ResumeRegistry(root) as r:
        r.bind("owner","chat1","task1",P)
        with pytest.raises(ResumeHold,match="authorization"):
            invoke(r,seen,auth=lambda *_:len(seen)<2)
        assert r.db.execute("SELECT state FROM binding").fetchone()[0]=="active"
        assert seen==["inspect","test"]
        assert invoke(r,seen)["status"]=="verified"
        assert seen==["inspect","test"]
