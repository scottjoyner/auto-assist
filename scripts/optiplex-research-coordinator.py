#!/usr/bin/env python3
"""Reproduce a pinned historical research workflow; never submit live inference."""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
from pathlib import Path


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(filename))
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


derived = load('derived', 'optiplex-derived-context.py')
rep = load('replication', 'optiplex-counterbalanced-replication.py')
review = load('review', 'optiplex-review-attestation.py')
q = rep.q
HISTORICAL_FILE = '0ecfa5ab943e207a057218b147bf148e455d710241cc0770a6593a81749e7687'
INDEX = 'f88b92d9ac460ec8677b6924142f1e05ea61dc699c30cea0846a534d936452ea'
PACKED = 'a0a519dd3131d3a337df3054b9fb08a1acfcf0969f13757405aef9272e8ea2bd'
SENSORGRAFT = '29e88c557a64fa230a05c972e29b1b5d87bde2637379110917f882344223886e'


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def bounded_read(path, limit):
    with Path(path).open('rb') as stream:
        raw = stream.read(limit+1)
    if len(raw)>limit:
        raise ValueError('input_bound')
    return raw


def historical(raw):
    # Deliberately restricted to the previously captured research receipt. A
    # caller-supplied hash is not a provenance grant for arbitrary new records.
    if sha(raw)!=HISTORICAL_FILE:
        raise ValueError('historical_receipt_pin')
    doc=rep.c.parse(raw)
    if doc['evidence_sha256']!=derived.bridge.LIVE:
        raise ValueError('historical_receipt_identity')
    return doc


def handoff():
    p=rep.plan()
    rep.validate_plan(p)
    return {'next_action':'AWAIT_EXPLICIT_LIVE_REPLICATION_AUTHORIZATION','plan':p,'max_requests':12,'max_completion_tokens':192,'production_admission':False,'execution_authorized':False,'promotion_authorized':False,'admission':'HOLD'}


def coordinate(receipt, model, packed, index, journal_root, sg, *, pending_run=None):
    raw=bounded_read(receipt,rep.c.MAX_BYTES)
    doc=historical(raw)
    index_raw=bounded_read(index,derived.bridge.index.MAX_BYTES)
    if sha(index_raw)!=INDEX:
        raise ValueError('index_pin')
    context=derived.derive(raw)
    retrieval=derived.evaluate(raw,context,sha(context),Path(model),Path(packed),PACKED,index_raw,INDEX,Path(journal_root),Path(sg),SENSORGRAFT)
    if retrieval['native_python_order_parity'] is not True or retrieval['canonical_readback_verified'] is not True or retrieval['distinct_receipts']!=1:
        raise ValueError('retrieval_qualification')
    strategy=rep.strategy.evaluate([raw])
    pending=None if pending_run is None else review.reconcile.reconcile(pending_run)
    if pending is not None and pending['eligible_receipts']!=[]:
        raise ValueError('unexpected_eligible_receipts')
    body={'schema':'fleet.research_coordinator.v1','state':'HISTORICAL_REPLAY_VERIFIED_EXECUTION_HOLD','receipt_id':doc['evidence_sha256'],'historical_file_sha256':HISTORICAL_FILE,'derived_context_sha256':sha(context),'index_sha256':INDEX,'packed_binary_sha256':PACKED,'sensorgraft_binary_sha256':SENSORGRAFT,'retrieval':retrieval,'strategy':strategy,'pending_run_review':pending,'handoff':handoff(),'distinct_historical_receipts':1,'new_live_requests':0,'new_eligible_receipts':0,'independent_source_authentication':False,'native_magnitude_integration_verified':False,'admission':'HOLD','promotion_authorized':False}
    return {'coordinator':body,'coordinator_sha256':q.digest(body)}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    for name in ('receipt','model','packed','index','journal-root','sg'):
        p.add_argument('--'+name,required=True,type=Path)
    p.add_argument('--pending-run',type=Path)
    a=p.parse_args()
    print(json.dumps(coordinate(a.receipt,a.model,a.packed,a.index,a.journal_root,a.sg,pending_run=a.pending_run),sort_keys=True))
    return 2


if __name__=='__main__':
    raise SystemExit(main())
