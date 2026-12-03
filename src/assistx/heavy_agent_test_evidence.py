"""Owner-approved local pytest acceptance, bound to a pinned Git revision.

Not a sandbox: only trusted source and test suites may run. Before/after
Git inspection does not prove immutability during execution; use an exclusive
isolated checkout in production. Never accept a model-supplied command.
"""
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time
from uuid import uuid4
import xml.etree.ElementTree as ET

from .heavy_agent_git_evidence import GitPin, inspect
from .heavy_agent_task_contract import Observation

@dataclass(frozen=True)
class TestPin:
    git: GitPin
    suite_id: str
    files: tuple[str, ...]
    min_tests: int

    def __post_init__(self):
        if (not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", self.suite_id)
            or not isinstance(self.files,tuple) or not 1<=len(self.files)<=128
            or len(set(self.files))!=len(self.files)
            or any(not re.fullmatch(r"tests/(?:[a-zA-Z0-9_-]+/)*test_[a-zA-Z0-9_]+\.py",p)
                   for p in self.files)
            or type(self.min_tests) is not int or not 1<=self.min_tests<=100000):
            raise ValueError("invalid approved test suite")

def run_tests(pin, deadline):
    before=inspect(pin.git,deadline)
    if before["git.clean"]!="clean" or before["git.scope"]!="within_scope":
        raise ValueError("source acceptance failed")
    root=pin.git.root.resolve()
    for file in pin.files:
        p=root/file
        if not p.is_file() or p.resolve()!=p or p.is_symlink():
            raise ValueError("invalid test path")
    remaining=deadline-time.monotonic()
    if remaining<=0: raise TimeoutError("test deadline")
    # Remove inherited pytest arguments and Python import overrides.
    env={k:v for k,v in os.environ.items() if not k.startswith(("PYTEST_","PYTHON","GIT_"))}
    env.update({"PYTHONPATH":str(root/"src"),"PYTHONDONTWRITEBYTECODE":"1",
                "PYTEST_DISABLE_PLUGIN_AUTOLOAD":"1"})
    with tempfile.TemporaryDirectory(prefix="heavy-acceptance-") as tmp:
        xml=Path(tmp)/"results.xml"
        log=Path(tmp)/"output"
        with log.open("wb") as output:
            process=subprocess.Popen([sys.executable,"-m","pytest","-q","-p","no:cacheprovider",
                "--junitxml",str(xml),*pin.files],cwd=root,env=env,stdout=output,
                stderr=subprocess.STDOUT,start_new_session=True)
            try:
                rc=process.wait(timeout=max(0.001,deadline-time.monotonic()))
            except subprocess.TimeoutExpired:
                os.killpg(process.pid,signal.SIGKILL)
                process.wait()
                raise TimeoutError("test deadline")
        after=inspect(pin.git,deadline)
        if before!=after: raise ValueError("source changed during tests")
        if not xml.is_file() or xml.stat().st_size>16*1024*1024:
            raise ValueError("missing or oversized test report")
        raw=xml.read_bytes()
        if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
            raise ValueError("unsupported test report")
        tree=ET.fromstring(raw)
        cases=list(tree.iter("testcase"))
        failed=sum(c.find("failure") is not None or c.find("error") is not None for c in cases)
        skipped=sum(c.find("skipped") is not None for c in cases)
        count=len(cases)
        passed=rc==0 and count>=pin.min_tests and failed==0 and skipped==0
        return {"head":pin.git.head,"tree":before["git.tree"],"suite_id":pin.suite_id,
                "tests":count,"failed":failed,"skipped":skipped,"exit_code":rc,
                "report_sha256":hashlib.sha256(raw).hexdigest(),
                "status":"pass" if passed else "fail"}

def observe_tests(contract,pin,deadline):
    matches=[r for r in contract.requirements if r.kind=="test"
        and r.target==pin.git.target and r.check_id=="pytest."+pin.suite_id]
    if len(matches)!=1: raise ValueError("exactly one approved test requirement required")
    r=matches[0]
    result=run_tests(pin,deadline)
    observed=pin.git.head+":"+pin.suite_id+":"+result["status"]
    return Observation(contract.fingerprint,r.requirement_id,r.target,r.check_id,
        "pytest-"+uuid4().hex,int(time.time()*1000),
        "pass" if result["status"]=="pass" and observed==r.expected else "fail",observed),result
