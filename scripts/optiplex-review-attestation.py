#!/usr/bin/env python3
"""Verify a detached reviewer signature; never infer source or execution authority."""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile

SPEC = importlib.util.spec_from_file_location('reconcile', Path(__file__).with_name('optiplex-reconcile-replication.py'))
assert SPEC and SPEC.loader
reconcile = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(reconcile)
q = reconcile.q
HEX = reconcile.c.HEX
ED25519_PREFIX = bytes.fromhex('302a300506032b6570032100')


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def statement(report, reviewer_key_sha256):
    ids = report.get('review_candidate_receipt_ids')
    if report.get('status')!='CLIENT_OBSERVATIONS_REVIEW_REQUIRED' or report.get('synthetic_fixture') is not False or report.get('verified_complete') is not True or report.get('source_authenticated') is not False or report.get('admission')!='HOLD' or report.get('eligible_receipts')!=[]:
        raise ValueError('review_ineligible')
    if not isinstance(ids,list) or len(ids)!=2 or len(set(ids))!=2 or any(not isinstance(v,str) or not HEX.fullmatch(v) for v in ids) or not isinstance(report.get('manifest_sha256'),str) or not HEX.fullmatch(report['manifest_sha256']) or not isinstance(reviewer_key_sha256,str) or not HEX.fullmatch(reviewer_key_sha256):
        raise ValueError('review_identity')
    return {'schema':'fleet.detached_reviewer_attestation.v1','purpose':'review_manifest_only','manifest_sha256':report['manifest_sha256'],'receipt_ids':ids,'plan_sha256':reconcile.rep.plan()['plan_sha256'],'reviewer_key_sha256':reviewer_key_sha256,'admission':'HOLD','source_authenticated':False,'execution_authorized':False,'promotion_authorized':False}


def verify_statement(report, raw, signature, public_der, pinned_key_sha256):
    # Caller must obtain the pin through a separately governed trust channel.
    if len(public_der)!=44 or not public_der.startswith(ED25519_PREFIX) or sha(public_der)!=pinned_key_sha256:
        raise ValueError('reviewer_key_pin')
    expected=q.canonical(statement(report,pinned_key_sha256))
    if len(raw)>8192 or raw!=expected or len(signature)!=64:
        raise ValueError('attestation_contract')
    with tempfile.TemporaryDirectory(prefix='optiplex-review-verify-') as scratch:
        root=Path(scratch)
        for name,data in [('key.der',public_der),('statement.json',raw),('signature.bin',signature)]:
            with (root/name).open('xb') as stream:
                stream.write(data)
        r=subprocess.run(['/usr/bin/openssl','pkeyutl','-verify','-pubin','-keyform','DER','-inkey',str(root/'key.der'),'-rawin','-in',str(root/'statement.json'),'-sigfile',str(root/'signature.bin')],capture_output=True,timeout=5,check=False)
        if r.returncode!=0:
            raise ValueError('review_signature_invalid')
    return {'schema':'fleet.reviewer_verification.v1','statement_sha256':sha(raw),'signature_sha256':sha(signature),'reviewer_key_sha256':pinned_key_sha256,'manifest_sha256':report['manifest_sha256'],'reviewer_signature_verified':True,'trust_anchor_independently_established':False,'source_authenticated':False,'execution_order_independently_authenticated':False,'eligible_receipts':[],'execution_authorized':False,'promotion_authorized':False,'admission':'HOLD'}


def verify_run(root, raw, signature, public_der, pinned_key_sha256):
    report=reconcile.reconcile(root)
    result=verify_statement(report,raw,signature,public_der,pinned_key_sha256)
    if reconcile.reconcile(root)!=report:
        raise ValueError('run_changed')
    return result
