from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
import pytest
from assistx.heavy_agent_checkpoint import Invocation,Checkpoint,CheckpointHold
from assistx.heavy_agent_delivery import DeliveryStore

PIN=Invocation("owner","chat","call","a"*64,"b"*64)
def auth(_):return True
@pytest.fixture
def root(tmp_path):
    tmp_path.chmod(0o700)
    return tmp_path
def result(store,status="verified"):
    b={"schema":"heavy-delivery.v1","contract_sha256":PIN.contract_sha256,
       "status":status,"requirements":[],"sections":[],"admission_granted":False}
    return {"status":status,"contract_sha256":PIN.contract_sha256,
            "delivery":store.put(b),"admission_granted":False}
def test_concurrent_duplicate_invocation_fenced(root):
    c=Checkpoint(root,PIN,initialize=True);s=DeliveryStore(root)
    entered=Event();release=Event()
    def execute():
        entered.set();assert release.wait(5)
        return result(s)
    with ThreadPoolExecutor(max_workers=1) as pool:
        f=pool.submit(c.run,auth,s,execute)
        try:
            assert entered.wait(5)
            with pytest.raises(CheckpointHold,match="unresolved"):
                Checkpoint(root,PIN).run(auth,s,lambda:pytest.fail("re-execution"))
        finally:release.set()
        assert f.result(timeout=5)["status"]=="verified"
def test_crash_never_reexecutes(root):
    c=Checkpoint(root,PIN,initialize=True);s=DeliveryStore(root)
    def fail():raise RuntimeError("interrupted")
    with pytest.raises(RuntimeError):c.run(auth,s,fail)
    with pytest.raises(CheckpointHold,match="unresolved"):
        Checkpoint(root,PIN).run(auth,s,lambda:pytest.fail("re-execution"))
def test_hold_not_silently_retried(root):
    c=Checkpoint(root,PIN,initialize=True);s=DeliveryStore(root)
    assert c.run(auth,s,lambda:result(s,"hold"))["status"]=="hold"
    assert Checkpoint(root,PIN).run(auth,s,lambda:pytest.fail("re-execution"))["status"]=="historical_hold"
def test_cross_identity_and_missing_file(root):
    with pytest.raises(CheckpointHold):Checkpoint(root,PIN)
    Checkpoint(root,PIN,initialize=True)
    for p in (replace(PIN,principal="other"),replace(PIN,conversation="other"),
              replace(PIN,plan_sha256="c"*64)):
        with pytest.raises(CheckpointHold):Checkpoint(root,p)
def test_missing_bundle_not_reexecuted(root):
    c=Checkpoint(root,PIN,initialize=True);s=DeliveryStore(root)
    r=c.run(auth,s,lambda:result(s))
    (root/(r["delivery"]["bundle_sha256"]+".json")).unlink()
    with pytest.raises(FileNotFoundError):
        Checkpoint(root,PIN).run(auth,s,lambda:pytest.fail("re-execution"))
