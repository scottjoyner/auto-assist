"""Mobile admission contract; optional exact existing broker-ledger integration."""
import importlib.util
import json
import os
import time
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI
from fastapi.testclient import TestClient
from assistx import executor_security as auth, mobile_agent_routes as mobile
from assistx.mobile_request_digest import mobile_request_digest
from assistx.mobile_broker_admission import (MobileAdmissionDenied, MobileTarget, MobilePermit,
    MobileBrokerAdmission, identity_from_claim, permit_payload, canonical, _DOMAIN)
from test_owner_signed_router_contract import NativeMemoryFake, task, token_response, OWNER_A, OWNER_B

class ContractLedger:
    """Test double only; production must use the existing bound broker ledger."""
    def __init__(self):self.rows={};self.permits=set()
    def reserve(self,*,attempt_id,request_sha256,plan_sha256,preflight_permit_id,now_ms):
        if attempt_id in self.rows or preflight_permit_id in self.permits or any(r[0]==request_sha256 for r in self.rows.values()):raise ValueError()
        self.rows[attempt_id]=(request_sha256,plan_sha256,'reserved');self.permits.add(preflight_permit_id)
    def mark_dispatch_bound(self,*,attempt_id,request_sha256,plan_sha256,dispatch_permit_id,now_ms):
        if self.rows.get(attempt_id)!=(request_sha256,plan_sha256,'reserved') or dispatch_permit_id in self.permits:raise ValueError()
        self.rows[attempt_id]=(request_sha256,plan_sha256,'dispatch_started');self.permits.add(dispatch_permit_id)
    def state(self,attempt):return self.rows.get(attempt,(None,None,None))[2]

@pytest.fixture(params=['contract','existing-ledger'])
def ledger(request,tmp_path):
    if request.param=='contract':return ContractLedger()
    location=os.getenv('ASSISTX_TEST_EXISTING_BROKER_LEDGER_SOURCE')
    if not location:pytest.skip('independent broker source not present in this checkout')
    spec=importlib.util.spec_from_file_location('assistx._mobile_test_existing_broker',location)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    root=tmp_path/'broker';root.mkdir(mode=0o700)
    return module.DispatchPermitLedger(root/'attempts.sqlite3')

@pytest.fixture
def harness(monkeypatch,ledger):
    monkeypatch.setenv('ASSISTX_REQUIRE_OWNER_BINDING','true')
    monkeypatch.setenv('ASSISTX_EXECUTOR_BOOTSTRAP_TOKEN','synthetic-bootstrap-only')
    monkeypatch.setenv('KIPNERTER_MOBILE_MODEL_HANDLE_SECRET','synthetic-test-only')
    key=Ed25519PrivateKey.generate();owner=Ed25519PrivateKey.generate()
    codec=auth.ExecutorTokenCodec(private_key=key,key_id='test-mobile');verifier=auth.ExecutorTokenCodec(public_key=key.public_key(),key_id='test-mobile')
    monkeypatch.setattr(auth.ExecutorTokenCodec,'signer_from_env',classmethod(lambda cls:codec))
    fp='sha256:'+'a'*64;handle=mobile._mobile_model_handle({'artifact_fingerprint':fp})
    monkeypatch.setattr(mobile,'_current_runtime_projection',lambda:{'generation':81,'expires_at_ms':int(time.time()*1000)+60000,'providers':[{'models':[{'artifact_fingerprint':fp,'alias':'fixture'}]}]})
    payload=mobile._mobile_model_router_payload(mobile.MobileModelChatIn(model_handle=handle,messages=[{'role':'user','content':'synthetic'}],max_tokens=16,stream=False),{'artifact_fingerprint':fp},mobile_request_id='kmr:'+'b'*32)
    def issue(principal=OWNER_A,claim='claim-alpha',wire=payload):
        t=task(principal,claim=claim);t.update(kind='mobile_model_inference_v1',payload_json=json.dumps(wire),mobile_wire_sha256=mobile_request_digest(wire))
        app=FastAPI();app.include_router(auth.build_executor_security_router(lambda:NativeMemoryFake(t)))
        response=token_response(TestClient(app),claim=claim);assert response.status_code==200,response.text
        return response.json()['token']
    token=issue();target=MobileTarget('runtime-a',3,fp);now=[int(time.time()*1000)];allow=[True]
    broker=MobileBrokerAdmission(ledger=ledger,claim_verifier=verifier,owner_public_key=owner.public_key(),authority_id='owner-a',authority_generation=2,broker_id='broker-a',broker_generation=4,live_check=lambda *_:allow[0],clock_ms=lambda:now[0])
    def permit(phase,attempt,*,t=token,p=payload,r=target,signer=owner,changes=None):
        ident=identity_from_claim(token=t,verifier=verifier,payload=p,target=r,now_ms=now[0]);doc=permit_payload(identity=ident,attempt_id=attempt,phase=phase,authority_id='owner-a',authority_generation=2,broker_id='broker-a',broker_generation=4,permit_id=uuid4().hex,issued_at_ms=now[0],expires_at_ms=now[0]+10000)
        doc.update(changes or {});raw=canonical(doc);return MobilePermit(raw.decode(),signer.sign(_DOMAIN+raw).hex())
    def consume(phase,attempt,*,t=token,p=payload,r=target,proof=None):
        return broker.consume(token=t,payload=p,target=r,attempt_id=attempt,permit=proof or permit(phase,attempt,t=t,p=p,r=r),phase=phase)
    return issue,token,payload,target,permit,consume,allow,now,ledger,verifier


def test_exact_mobile_reservation_and_dispatch(harness):
    issue,token,payload,target,permit,consume,allow,now,ledger,verifier=harness;a=uuid4().hex
    original=consume('preflight',a);assert ledger.state(a)=='reserved'
    # A fresh independent permit cannot change the selected runtime or active claim.
    for kwargs in ({'r':replace(target,runtime_generation=4)},{'t':issue(claim='claim-reissued')}):
        with pytest.raises(MobileAdmissionDenied):consume('dispatch',a,**kwargs)
    assert ledger.state(a)=='reserved'
    renewed=issue();assert consume('dispatch',a,t=renewed).reservation_sha256==original.reservation_sha256
    assert ledger.state(a)=='dispatch_started'
    for t in (token,renewed,issue(claim='claim-reissued')):
        with pytest.raises(MobileAdmissionDenied):consume('preflight',uuid4().hex,t=t)
    # Even a newly signed altered payload cannot spend a second reservation.
    changed={**payload,'max_tokens':17};changed_token=issue(wire=changed)
    with pytest.raises(MobileAdmissionDenied):consume('preflight',uuid4().hex,t=changed_token,p=changed)
    assert consume('preflight',uuid4().hex,t=issue(OWNER_B)).reservation_sha256!=original.reservation_sha256


def test_invalid_permits_never_reserve(harness):
    issue,token,payload,target,permit,consume,allow,now,ledger,verifier=harness;a=uuid4().hex
    for proof in (permit('preflight',a,signer=Ed25519PrivateKey.generate()),permit('dispatch',a),permit('preflight',a,changes={'authority_generation':3}),permit('preflight',a,changes={'broker_generation':5}),permit('preflight',a,changes={'expires_at_ms':now[0]})):
        with pytest.raises(MobileAdmissionDenied):consume('preflight',a,proof=proof)
    proof=permit('preflight',a);allow[0]=False
    with pytest.raises(MobileAdmissionDenied):consume('preflight',a,proof=proof)
    assert ledger.state(a) is None
    allow[0]=True;now[0]+=10001
    with pytest.raises(MobileAdmissionDenied):consume('preflight',a,proof=proof)
    assert ledger.state(a) is None

@pytest.mark.parametrize("phase", ["preflight", "dispatch"])
def test_expired_acknowledgement_denies_without_releasing_spent_permit(harness, monkeypatch, phase):
    issue,token,payload,target,permit,consume,allow,now,ledger,verifier=harness
    attempt=uuid4().hex
    if phase == "dispatch":
        consume("preflight", attempt)
    proof=permit(phase,attempt,changes={"expires_at_ms":now[0]+1})
    method="reserve" if phase=="preflight" else "mark_dispatch_bound"
    original=getattr(ledger,method)

    def slow_ack(**kwargs):
        result=original(**kwargs)
        now[0]+=1
        return result

    with monkeypatch.context() as scoped:
        scoped.setattr(ledger,method,slow_ack)
        with pytest.raises(MobileAdmissionDenied):
            consume(phase,attempt,proof=proof)
    expected="reserved" if phase=="preflight" else "dispatch_started"
    assert ledger.state(attempt)==expected
    # A fresh permit cannot replay an already-spent phase.
    with pytest.raises(MobileAdmissionDenied):
        consume(phase,attempt)
    assert ledger.state(attempt)==expected


@pytest.mark.parametrize('case',['valid','paused','pausing','changed_owner','changed_claim','changed_generation','changed_wire','wrong_kind','expired_lease','expired_projection','slot_denied','slot_error','strict_disabled','stale_read','revoked_during_slot','wire_changed_during_slot','projection_changed_during_slot','owner_changed_during_slot','second_read_error'])
def test_live_admission_uses_authoritative_claim_and_slot(harness,monkeypatch,case):
    from assistx.mobile_broker_admission import MobileLiveAdmissionCheck
    issue,token,payload,target,permit,consume,allow,now,ledger,verifier=harness
    claims=verifier.decode(token,audience='auto-router')
    ident=identity_from_claim(token=token,verifier=verifier,payload=payload,target=target,now_ms=now[0])
    current=int(time.time()*1000)
    row={'status':'RUNNING','agent_id':claims['agent_id'],'claim_id':claims['claim_id'],
        'owner_issuer':claims['owner_issuer'],'owner_subject':claims['owner_subject'],
        'lease_expires_at_ts':current+120000,'projection_generation':claims['projection_generation'],
        'projection_status':'approved','projection_expires_at_ts':current+120000,
        'kind':'mobile_model_inference_v1','mobile_wire_sha256':mobile_request_digest(payload)}
    changes={'paused':{'status':'PAUSED'},'pausing':{'status':'PAUSING'},'changed_owner':{'owner_subject':'other'},
        'changed_claim':{'claim_id':'other'},'changed_generation':{'projection_generation':82},
        'changed_wire':{'mobile_wire_sha256':'0'*64},'wrong_kind':{'kind':'other'},
        'expired_lease':{'lease_expires_at_ts':current-1},'expired_projection':{'projection_expires_at_ts':current-1}}
    row.update(changes.get(case,{}));reads=[];slots=[]
    class Fake:
        def _session(self):return self
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def close(self):pass
        def run(self,query,params):
            assert params=={'task_id':claims['task_id']}
            assert 't.mobile_wire_sha256 AS mobile_wire_sha256' in query and 't.kind AS kind' in query
            reads.append(params)
            return self
        def single(self):
            if case == 'second_read_error' and len(reads) == 2:
                raise RuntimeError('authoritative state unavailable')
            return row
    def slot_check(t,g,i,phase):
        assert (t,g,i,phase)==(target,claims['projection_generation'],ident,'dispatch')
        slots.append(phase)
        if case=='slot_error':raise RuntimeError('unavailable')
        if case == 'revoked_during_slot': row['status'] = 'PAUSED'
        if case == 'wire_changed_during_slot': row['mobile_wire_sha256'] = '0' * 64
        if case == 'projection_changed_during_slot': row['projection_generation'] += 1
        if case == 'owner_changed_during_slot': row['owner_subject'] = 'other'
        return case!='slot_denied'
    if case=='strict_disabled':monkeypatch.setenv('ASSISTX_REQUIRE_OWNER_BINDING','false')
    check=MobileLiveAdmissionCheck(verifier=verifier,neo_factory=Fake,slot_check=slot_check,
        clock_ms=(lambda:current+10000) if case=='stale_read' else (lambda:int(time.time()*1000)))
    assert check(token,ident,target,'dispatch') is (case=='valid')
    post_slot_cases = {'valid','revoked_during_slot','wire_changed_during_slot',
                       'projection_changed_during_slot','owner_changed_during_slot','second_read_error'}
    assert bool(slots) is (case in post_slot_cases | {'slot_denied','slot_error'})
    assert len(reads) == (2 if case in post_slot_cases else 0 if case == 'strict_disabled' else 1)
