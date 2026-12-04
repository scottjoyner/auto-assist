from dataclasses import replace
import hashlib
import pytest
from assistx.heavy_agent_context import Assignment
from assistx.heavy_agent_task_contract import Contract,Requirement
from assistx.heavy_agent_delivery import assemble,DeliveryStore,DeliveryHold,Review

C=Contract("Review source and verify results",(
    Requirement("review","answer","repo","review","complete"),
    Requirement("test","test","repo","tests","pass")))
A=(Assignment("a","engineering",("review",),(),8192),
   Assignment("b","verification",("test",),(),8192))
TEXT="Full specialist response 😀\n"*1000
def result():
    return {"results":[{"task_id":"a","status":"verified","answer":TEXT,
        "slot_receipt":"slot-a","completion_tokens":3000},
        {"task_id":"b","status":"unverified","answer":"Test evidence",
        "slot_receipt":"slot-b","completion_tokens":20}]}
def check(c,r,a,answer,sha):
    return Review(c.fingerprint,r.requirement_id,a.task_id,sha,"review-"+r.requirement_id,True)


def read_page(store,sha,contract_sha256,task_id,**kwargs):
    return store.page(sha,contract_sha256,task_id,principal="test-principal",
        grant="test-grant",binding="test-binding",
        read_if_authorized=lambda principal,grant,binding,identity,read:read(),**kwargs)

def test_lossless_delivery_and_independent_coverage(tmp_path):
    tmp_path.chmod(0o700)
    b=assemble(C,A,result(),check)
    assert b["status"]=="verified" and b["sections"][0]["answer"]==TEXT
    store=DeliveryStore(tmp_path)
    receipt=store.put(b)
    assert store.put(b)==receipt
    sha=receipt["bundle_sha256"];offset=0;parts=[]
    while offset is not None:
        page=read_page(store,sha,C.fingerprint,"a",offset=offset,limit=1001)
        parts.append(page["text"]);offset=page["next_offset"]
    assert "".join(parts)==TEXT
    assert page["answer_sha256"]==hashlib.sha256(TEXT.encode()).hexdigest()

def test_no_model_self_certification():
    b=assemble(C,A,result(),lambda *_:None)
    assert b["status"]=="hold"
    assert all(r["status"]=="unverified" for r in b["requirements"])
def test_wrong_answer_digest():
    b=assemble(C,A,result(),lambda *args:replace(check(*args),answer_sha256="0"*64))
    assert b["status"]=="hold"
def test_missing_section():
    r=result();r["results"].pop()
    b=assemble(C,A,r,check)
    assert b["status"]=="hold" and b["requirements"][1]["status"]=="missing"
def test_rejected_output_not_published():
    r=result();r["results"][0]["status"]="rejected"
    b=assemble(C,A,r,check)
    assert b["status"]=="hold" and len(b["sections"])==1
def test_overlapping_and_missing_assignments():
    with pytest.raises(DeliveryHold):assemble(C,A[:1],result(),check)
    with pytest.raises(DeliveryHold):assemble(C,(A[0],replace(A[1],requirement_ids=("review","test"))),result(),check)
def test_duplicate_result_receipts():
    r=result();r["results"][1]["slot_receipt"]="slot-a"
    with pytest.raises(DeliveryHold):assemble(C,A,r,check)
def test_replayed_verifier_receipt():
    b=assemble(C,A,result(),lambda *args:replace(check(*args),receipt_id="same"))
    assert b["status"]=="hold"
def test_corrupt_bundle_and_wrong_contract(tmp_path):
    tmp_path.chmod(0o700)
    s=DeliveryStore(tmp_path);r=s.put(assemble(C,A,result(),check))
    sha=r["bundle_sha256"]
    with pytest.raises(DeliveryHold):read_page(s,sha,"other","a")
    (tmp_path/(sha+".json")).write_text("{}")
    with pytest.raises(DeliveryHold,match="integrity"):read_page(s,sha,C.fingerprint,"a")


def test_page_requires_owner_mediated_authority(tmp_path):
    tmp_path.chmod(0o700)
    store=DeliveryStore(tmp_path)
    receipt=store.put(assemble(C,A,result(),check))
    with pytest.raises(DeliveryHold,match="owner-mediated delivery read required"):
        store.page(receipt["bundle_sha256"],C.fingerprint,"a")
    with pytest.raises(DeliveryHold,match="owner-mediated delivery read unavailable"):
        store.page(receipt["bundle_sha256"],C.fingerprint,"a",principal="p",grant="g",
            binding="b",read_if_authorized=lambda *_:(_ for _ in ()).throw(PermissionError("revoked")))

def test_page_rejects_non_owner_result_and_replayed_read_capability(tmp_path):
    tmp_path.chmod(0o700)
    store=DeliveryStore(tmp_path)
    receipt=store.put(assemble(C,A,result(),check))
    args=dict(principal="p",grant="g",binding="b")
    with pytest.raises(DeliveryHold,match="read incomplete"):
        store.page(receipt["bundle_sha256"],C.fingerprint,"a",**args,
            read_if_authorized=lambda *a:{})
    def replay(*a):
        read=a[-1]
        first=read()
        read()
        return first
    with pytest.raises(DeliveryHold,match="already used"):
        store.page(receipt["bundle_sha256"],C.fingerprint,"a",**args,read_if_authorized=replay)
