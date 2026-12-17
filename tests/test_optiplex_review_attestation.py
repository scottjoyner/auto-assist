from __future__ import annotations

import importlib.util
from pathlib import Path
import subprocess

import pytest

SPEC=importlib.util.spec_from_file_location('attest',Path(__file__).resolve().parents[1]/'scripts/optiplex-review-attestation.py')
assert SPEC and SPEC.loader
m=importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(m)


def report():
    # Synthetic review-shaped contract fixture, not a real run or source authentication.
    return {'status':'CLIENT_OBSERVATIONS_REVIEW_REQUIRED','synthetic_fixture':False,'verified_complete':True,'source_authenticated':False,'admission':'HOLD','eligible_receipts':[],'review_candidate_receipt_ids':['1'*64,'2'*64],'manifest_sha256':'3'*64}


@pytest.fixture
def signed(tmp_path):
    key=tmp_path/'fixture-private.pem'
    pub=tmp_path/'fixture-public.der'
    msg=tmp_path/'statement.json'
    sig=tmp_path/'signature.bin'
    subprocess.run(['/usr/bin/openssl','genpkey','-algorithm','ED25519','-out',str(key)],check=True,capture_output=True)
    subprocess.run(['/usr/bin/openssl','pkey','-in',str(key),'-pubout','-outform','DER','-out',str(pub)],check=True,capture_output=True)
    public=pub.read_bytes()
    pin=m.sha(public)
    raw=m.q.canonical(m.statement(report(),pin))
    msg.write_bytes(raw)
    subprocess.run(['/usr/bin/openssl','pkeyutl','-sign','-inkey',str(key),'-rawin','-in',str(msg),'-out',str(sig)],check=True,capture_output=True)
    return raw,sig.read_bytes(),public,pin


def test_valid_signature_no_authority(signed):
    r=m.verify_statement(report(),*signed)
    assert r['reviewer_signature_verified'] and not r['source_authenticated']
    assert not r['trust_anchor_independently_established'] and not r['eligible_receipts']
    assert not r['execution_authorized'] and not r['promotion_authorized'] and r['admission']=='HOLD'


def test_wrong_pin(signed):
    raw,sig,pub,_=signed
    with pytest.raises(ValueError,match='reviewer_key_pin'):
        m.verify_statement(report(),raw,sig,pub,'0'*64)


def test_changed_signature(signed):
    raw,sig,pub,pin=signed
    with pytest.raises(ValueError,match='review_signature_invalid'):
        m.verify_statement(report(),raw,bytes([sig[0]^1])+sig[1:],pub,pin)


def test_changed_manifest(signed):
    r=report()
    r['manifest_sha256']='4'*64
    with pytest.raises(ValueError,match='attestation_contract'):
        m.verify_statement(r,*signed)


def test_authority_escalation(signed):
    raw,sig,pub,pin=signed
    with pytest.raises(ValueError,match='attestation_contract'):
        m.verify_statement(report(),raw.replace(b'"execution_authorized":false',b'"execution_authorized":true'),sig,pub,pin)


@pytest.mark.parametrize('status',['SYNTHETIC_EXCLUDED','INCOMPLETE_EXCLUDED'])
def test_ineligible(status,signed):
    r=report()
    r['status']=status
    with pytest.raises(ValueError,match='review_ineligible'):
        m.verify_statement(r,*signed)
