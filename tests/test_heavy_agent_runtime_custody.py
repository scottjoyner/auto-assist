from dataclasses import replace
import mmap
import os
import socket
import subprocess
import sys
import time
import pytest
from assistx.heavy_agent_runtime_custody import inspect,OwnerAttest
from assistx.heavy_agent_native_transport import NativePin
from assistx.lfm3_admitted_runner import RuntimePin,AdmittedTarget,AdmissionUnavailable
from assistx.heavy_agent_capacity import Profile

@pytest.fixture
def runtime(tmp_path):
    path=tmp_path/"model.gguf"
    path.write_bytes(b"fixture"*1024)
    with path.open("rb") as f, mmap.mmap(f.fileno(),0,access=mmap.ACCESS_READ) as m, socket.socket() as s:
        s.bind(("127.0.0.1",0));s.listen()
        port=s.getsockname()[1]
        yield path,port,inspect(os.getpid(),port,path)

def test_real_kernel_listener_and_mapping(runtime):
    path,port,w=runtime
    assert w==inspect(os.getpid(),port,path)
    assert w.model_file.inode==path.stat().st_ino
    assert w.listener_inode>0 and len(w.command_sha256)==64
def test_parent_supervisor_can_attest_child_runtime_under_restrictive_procfs_policy(tmp_path):
    path=tmp_path/"child-model.gguf"
    path.write_bytes(b"fixture"*1024)
    script=("import mmap,socket,sys,time; "
            "f=open(sys.argv[1],'rb'); m=mmap.mmap(f.fileno(),0,access=mmap.ACCESS_READ); "
            "s=socket.socket(); s.bind(('127.0.0.1',0)); s.listen(); "
            "print(s.getsockname()[1],flush=True); time.sleep(20)")
    child=subprocess.Popen([sys.executable,"-c",script,str(path)],
        stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
    try:
        line=child.stdout.readline().strip()
        assert line.isdigit() and child.poll() is None
        witness=inspect(child.pid,int(line),path)
        assert witness.pid==child.pid and witness.model_file.inode==path.stat().st_ino
    finally:
        child.terminate()
        try:child.wait(timeout=3)
        except subprocess.TimeoutExpired:
            child.kill();child.wait(timeout=3)

def test_procfs_permission_policy_is_reported_without_weakening_it(runtime,monkeypatch):
    import assistx.heavy_agent_runtime_custody as custody
    path,port,_=runtime
    def denied(*_):raise PermissionError("ptrace policy")
    monkeypatch.setattr(custody,"_mapped",denied)
    with pytest.raises(AdmissionUnavailable,match="procfs access denied by host policy"):
        inspect(os.getpid(),port,path)

def test_unmapped_artifact_and_wrong_listener_rejected(runtime,tmp_path):
    path,port,w=runtime
    other=tmp_path/"other";other.write_bytes(b"not mapped")
    with pytest.raises(AdmissionUnavailable):inspect(os.getpid(),port,other)
    with socket.socket() as s:
        s.bind(("127.0.0.1",0))
        with pytest.raises(AdmissionUnavailable):inspect(os.getpid(),s.getsockname()[1],path)
def test_wildcard_listener_rejected(runtime):
    path,_,_=runtime
    with socket.socket() as s:
        s.bind(("0.0.0.0",0));s.listen()
        with pytest.raises(AdmissionUnavailable):inspect(os.getpid(),s.getsockname()[1],path)
def test_attest_requires_exact_pin_and_current_authorization(runtime):
    path,port,w=runtime
    target=AdmittedTarget(RuntimePin("node","runtime","instance","sha256:"+"a"*64),
                         "model",1,int(time.time()*1000)+60000)
    profile=Profile("profile","model",8192,4096,1,1024,10,10,5.,1.,True,True,True)
    pin=NativePin(port,"b"*64)
    auth=[True]
    a=OwnerAttest(target,profile,pin,path,w,lambda *_:auth[0])
    assert a(target,profile,pin)
    assert not a(replace(target,generation=2),profile,pin)
    assert not a(target,replace(profile,measured_slots=2),pin)
    auth[0]=False
    assert not a(target,profile,pin)
def test_model_path_replacement_fails_attestation(runtime):
    path,port,w=runtime
    target=AdmittedTarget(RuntimePin("node","runtime","instance","sha256:"+"a"*64),
                         "model",1,int(time.time()*1000)+60000)
    profile=Profile("profile","model",8192,4096,1,1024,10,10,5.,1.,True,True,True)
    pin=NativePin(port,"b"*64)
    a=OwnerAttest(target,profile,pin,path,w,lambda *_:True)
    path.rename(path.with_suffix(".old"));path.write_bytes(b"replacement")
    assert not a(target,profile,pin)
