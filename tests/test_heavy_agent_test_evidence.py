import subprocess
import time
from dataclasses import replace
import pytest
from assistx.heavy_agent_git_evidence import GitPin
from assistx.heavy_agent_test_evidence import TestPin as SuitePin,run_tests,observe_tests
from assistx.heavy_agent_task_contract import Contract,Requirement,evaluate

def make(tmp_path,source):
    def git(*args):
        return subprocess.check_output(["git","-C",str(tmp_path),*args],stderr=subprocess.DEVNULL).decode().strip()
    git("init");git("config","user.name","Test");git("config","user.email","test@example.invalid")
    (tmp_path/"README").write_text("base")
    git("add",".");git("commit","-m","base")
    base=git("rev-parse","HEAD")
    (tmp_path/"tests").mkdir()
    (tmp_path/"tests/test_case.py").write_text(source)
    git("add",".");git("commit","-m","candidate")
    return SuitePin(GitPin(tmp_path,"repo",base,git("rev-parse","HEAD"),
        ("tests/test_case.py",)),"focused",("tests/test_case.py",),1)

def deadline():return time.monotonic()+15

def test_actual_exact_head_receipt(tmp_path):
    pin=make(tmp_path,"def test_ok(): assert 1+1==2\n")
    c=Contract("Run pinned tests",(Requirement("test","test","repo","pytest.focused",
        pin.git.head+":focused:pass"),))
    obs,result=observe_tests(c,pin,deadline())
    assert result["tests"]==1 and evaluate(c,[obs])["status"]=="verified"

@pytest.mark.parametrize("source",["def test_bad(): assert False\n",
    "import pytest\n@pytest.mark.skip\ndef test_skip(): pass\n",
    "def test_ok(): pass\n"])
def test_failures_skips_and_insufficient_count(tmp_path,source):
    pin=replace(make(tmp_path,source),min_tests=2)
    assert run_tests(pin,deadline())["status"]=="fail"

def test_mutating_test_invalidates_acceptance(tmp_path):
    pin=make(tmp_path,"from pathlib import Path\ndef test_mutate(): Path('README').write_text('changed')\n")
    with pytest.raises(ValueError,match="source changed"):run_tests(pin,deadline())

def test_dirty_tree_rejected(tmp_path):
    pin=make(tmp_path,"def test_ok(): pass\n")
    (tmp_path/"README").write_text("dirty")
    with pytest.raises(ValueError,match="source acceptance"):run_tests(pin,deadline())

def test_no_arbitrary_command(tmp_path):
    pin=make(tmp_path,"def test_ok(): pass\n")
    with pytest.raises(ValueError):replace(pin,files=("-c","tests/test_case.py"))
