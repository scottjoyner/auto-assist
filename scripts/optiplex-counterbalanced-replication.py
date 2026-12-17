#!/usr/bin/env python3
"""Nonexecuting counterbalanced replication contract and receipt verifier."""
from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path

SPEC = importlib.util.spec_from_file_location('strategy', Path(__file__).with_name('optiplex-outcome-strategy.py'))
assert SPEC and SPEC.loader
strategy = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(strategy)
c = strategy.c
q = c.q
ORDERS = (q.CASES, tuple(reversed(q.CASES)))


def plan():
    body = {'schema':'fleet.counterbalanced_replication.v1','blocks':[{'block':i,'case_order':[list(x) for x in order]} for i,order in enumerate(ORDERS)],'max_requests':12,'max_completion_tokens_per_request':q.MAX_TOKENS,'max_total_completion_tokens':12*q.MAX_TOKENS,'concurrency':1,'temperature':0,'runtime_identity':{'host':q.capacity.HOST,'model':q.capacity.MODEL,'build':q.capacity.BUILD,'artifact_sha256':q.capacity.FINGERPRINT},'preconditions':['explicit_execution_authorization','idle_slots','resource_guard_pass','same_runtime_identity','exclusive_new_evidence_destination'],'status':'PROPOSED_NOT_EXECUTED','execution_authorized':False,'promotion_authorized':False,'admission':'HOLD'}
    return {'plan':body,'plan_sha256':q.digest(body)}


def validate_plan(value):
    if value != plan():
        raise ValueError('plan_mismatch')


def block_witness(raw, block, observed_order, *, synthetic):
    if type(block) is not int or block not in (0,1) or type(synthetic) is not bool:
        raise ValueError('block_contract')
    if observed_order != [list(x) for x in ORDERS[block]]:
        raise ValueError('order_mismatch')
    doc = c.parse(raw)
    body = {'schema':'fleet.counterbalanced_block.v1','plan_sha256':plan()['plan_sha256'],'block':block,'reported_execution_order':observed_order,'receipt':doc,'synthetic_fixture':synthetic,'order_independently_authenticated':False,'source_authenticated':False,'admission':'HOLD'}
    return {'block_witness':body,'block_sha256':q.digest(body)}


def verify_pair(blocks):
    if not isinstance(blocks,list) or len(blocks)!=2:
        raise ValueError('pair_count')
    raws = []
    provenance = set()
    for i, envelope in enumerate(blocks):
        body = envelope['block_witness']
        if body['block'] != i:
            raise ValueError('block_order')
        raw = q.canonical(body['receipt'])
        expected = block_witness(raw,i,body['reported_execution_order'],synthetic=body['synthetic_fixture'])
        if envelope != expected:
            raise ValueError('block_integrity')
        raws.append(raw)
        provenance.add(body['synthetic_fixture'])
    if len(provenance)!=1:
        raise ValueError('mixed_provenance')
    result = strategy.evaluate(raws)['witness']
    if result['distinct_receipts']!=2:
        raise ValueError('duplicate_block_receipt')
    return {'schema':'fleet.counterbalanced_pair_witness.v1','plan_sha256':plan()['plan_sha256'],'block_sha256':[x['block_sha256'] for x in blocks],'distinct_receipts':2,'matched_pairs':result['matched_pairs'],'paired_counts':result['paired_counts'],'order_contract_verified':True,'execution_order_independently_authenticated':False,'synthetic_fixture':provenance.pop(),'statistical_superiority_established':False,'execution_authorized':False,'promotion_authorized':False,'admission':'HOLD'}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.parse_args()
    print(json.dumps(plan(),sort_keys=True))
    return 2


if __name__=='__main__':
    raise SystemExit(main())
