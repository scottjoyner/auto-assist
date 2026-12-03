import subprocess
import time
from dataclasses import replace
import pytest
from assistx.heavy_agent_git_evidence import GitPin,inspect,observe
from assistx.heavy_agent_task_contract import Contract,Requirement,evaluate

@pytest.fixture
def repo(tmp_path):
    def git(*args):
        return subprocess.check_output(["git","-C",str(tmp_path),*args],stderr=subprocess.DEVNULL).decode().strip()
    git("init")
    git("config","user.name","Acceptance Test")
    git("config","user.email","acceptance@example.invalid")
    (tmp_path/"source.py").write_text("x=1\n")
    git("add","source.py");git("commit","-m","base")
    base=git("rev-parse","HEAD")
    (tmp_path/"source.py").write_text("x=2\n")
    git("commit","-am","candidate")
    head=git("rev-parse","HEAD")
    return GitPin(tmp_path,"repo",base,head,("source.py",)),git

def deadline():return time.monotonic()+15

def contract(pin):
    return Contract("Verify source revision, clean tree and allowed path scope",(
        Requirement("head","read",pin.target,"git.head",pin.head),
        Requirement("clean","read",pin.target,"git.clean","clean"),
        Requirement("scope","read",pin.target,"git.scope","within_scope"),
    ))

def check(pin,c=None):
    c=c or contract(pin)
    obs,audit=observe(c,pin,deadline())
    return evaluate(c,obs,audit=audit)

def test_real_git_acceptance(repo):
    pin,_=repo
    assert check(pin)["status"]=="verified"
    assert inspect(pin,deadline())["changed_paths"]==("source.py",)

def test_dirty_and_untracked(repo):
    pin,_=repo
    (pin.root/"extra.py").write_text("unexpected\n")
    assert check(pin)["status"]=="hold"

def test_wrong_head(repo):
    pin,git=repo
    git("checkout","--detach",pin.base)
    with pytest.raises(ValueError,match="head mismatch"):check(pin)

def test_scope(repo):
    pin,_=repo
    assert check(replace(pin,allowed_paths=("other.py",)))["status"]=="hold"

def test_missing_test_evidence_not_synthesized(repo):
    pin,_=repo
    c=contract(pin)
    c=replace(c,requirements=c.requirements+(Requirement("tests","test","repo","pytest","pass"),))
    r=check(pin,c)
    assert r["status"]=="hold" and r["requirements"][-1]["status"]=="missing"

def test_wrong_target(repo):
    pin,_=repo
    assert check(replace(pin,target="wrong"),contract(pin))["status"]=="hold"

def test_expired_deadline(repo):
    pin,_=repo
    with pytest.raises(TimeoutError):inspect(pin,time.monotonic()-1)
