#!/usr/bin/env python3
"""Read-only verification of complete replication runs; partial and synthetic runs are excluded."""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path

SPEC = importlib.util.spec_from_file_location('runner', Path(__file__).with_name('optiplex-replication-runner.py'))
assert SPEC and SPEC.loader
runner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runner)
rep = runner.rep
c = rep.c
q = rep.q
MAX_FILE = 65536


def read(root, name):
    p = root / name
    if p.is_symlink() or not p.is_file():
        raise ValueError('missing_or_nonregular_evidence')
    with p.open('rb') as stream:
        raw = stream.read(MAX_FILE+1)
    if len(raw)>MAX_FILE:
        raise ValueError('evidence_bound')
    doc = json.loads(raw,object_pairs_hook=c.unique_pairs,parse_constant=c.reject_constant)
    if q.canonical(doc)+b'\n' != raw:
        raise ValueError('noncanonical_evidence')
    return doc,hashlib.sha256(raw).hexdigest()


def reconcile(root):
    root = Path(root).resolve(strict=True)
    files = {}
    def take(name):
        doc, digest = read(root,name)
        files[name] = digest
        return doc
    rep.validate_plan(take('plan.json'))
    start = take('run-start.json')
    synthetic = start['synthetic_fixture']
    if type(synthetic) is not bool or start['source_authenticated'] is not False or start['admission']!='HOLD':
        raise ValueError('start_contract')
    result = take('result.json')
    if result['synthetic_fixture'] is not synthetic or result['admission']!='HOLD' or result['promotion_authorized'] is not False:
        raise ValueError('result_contract')
    if result['status']=='INCOMPLETE_HOLD':
        return {'status':'INCOMPLETE_EXCLUDED','eligible_receipts':[],'synthetic_fixture':synthetic,'admission':'HOLD','verified_complete':False,'source_authenticated':False}
    if result['status']!='COMPLETE_RESEARCH_WITNESS' or type(result['attempts']) is not int or result['attempts']!=12:
        raise ValueError('result_status')
    blocks = [take(f'block-{i}.json') for i in range(2)]
    pair = rep.verify_pair(blocks)
    if pair != result['pair'] or pair['synthetic_fixture'] is not synthetic:
        raise ValueError('pair_mismatch')
    tokens=0
    for block,order in enumerate(rep.ORDERS):
        receipt=blocks[block]['block_witness']['receipt']
        rows={(r['target'],r['variant']):r for r in receipt['evidence']['observations']}
        for i,case in enumerate(order,block*6+1):
            a=take(f'attempt-{i:02d}.json')
            o=take(f'observation-{i:02d}.json')
            for d in (a,o):
                if d['block']!=block or d['case']!=list(case) or d['synthetic_fixture'] is not synthetic:
                    raise ValueError('attempt_order_or_provenance')
            if a['max_completion_tokens']!=q.MAX_TOKENS or o['observation']!=rows[case]:
                raise ValueError('observation_mismatch')
            tokens+=rows[case]['completion_tokens']
    if tokens!=result['observed_completion_tokens'] or tokens>192:
        raise ValueError('token_mismatch')
    if set(p.name for p in root.iterdir())!=set(files):
        raise ValueError('unexpected_evidence_file')
    for name,digest in files.items():
        if read(root,name)[1]!=digest:
            raise ValueError('evidence_changed')
    # The caller still needs an independently trusted provenance decision. Never expose
    # fixture receipts or treat a self-reported live flag as authenticated authority.
    ids=[b['block_witness']['receipt']['evidence_sha256'] for b in blocks]
    return {'status':'SYNTHETIC_EXCLUDED' if synthetic else 'CLIENT_OBSERVATIONS_REVIEW_REQUIRED','eligible_receipts':[],'review_candidate_receipt_ids':[] if synthetic else ids,'verified_complete':True,'verified_files':len(files),'manifest_sha256':q.digest(files),'synthetic_fixture':synthetic,'source_authenticated':False,'admission':'HOLD','promotion_authorized':False}
