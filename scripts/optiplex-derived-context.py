#!/usr/bin/env python3
"""Deterministic, evidence-derived research views; no generated claims or admission."""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path

SPEC = importlib.util.spec_from_file_location('bridge', Path(__file__).with_name('optiplex-semantic-evidence.py'))
assert SPEC and SPEC.loader
bridge = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bridge)
c = bridge.c
# Queries are authored test labels, not independently held-out production queries.
QUERIES = (
    ('baseline_profile', 'Aggregate results for the simple reply with the word baseline template.', 'profile:baseline'),
    ('literal_profile', 'Aggregate results for the exact uppercase letters instruction without punctuation.', 'profile:literal'),
    ('ok_baseline', 'Individual OK trial using the baseline reply with the word instruction.', 'trial:OK:baseline'),
    ('ok_literal', 'Individual OK trial using the exact two uppercase letters instruction.', 'trial:OK:literal'),
    ('yes_baseline', 'Individual YES trial using the simple baseline instruction.', 'trial:YES:baseline'),
    ('yes_literal', 'Individual YES trial using the exact three uppercase letters instruction.', 'trial:YES:literal'),
    ('no_baseline', 'Individual NO trial using the simple baseline instruction.', 'trial:NO:baseline'),
    ('no_literal', 'Individual NO trial using the exact two uppercase letters instruction.', 'trial:NO:literal'),
)


def derive(raw):
    doc = c.parse(raw)
    e = doc['evidence']
    rid = doc['evidence_sha256']
    views = {}
    for variant in ('baseline', 'literal'):
        rows = [r for r in e['observations'] if r['variant'] == variant]
        summary = e['summary'][variant]
        exact_stopped = sum(r['exact_raw'] and r['stop_verified'] for r in rows)
        instruction = c.q.prompt('OK', variant)
        key = f'profile:{variant}'
        text = (f'Aggregate prompt qualification profile {variant}. Example instruction: {instruction} '
                f'Across {summary["trials"]} trials, {exact_stopped} exact raw matches with verified stop; '
                f'{summary["completion_tokens"]} completion tokens, {summary["elapsed_ms"]} milliseconds total. '
                'Client observation only, admission HOLD.')
        views[key] = {'receipt_sha256':rid, 'selector':key, 'text':text, 'context_sha256':hashlib.sha256(text.encode()).hexdigest()}
    for row in e['observations']:
        target, variant = row['target'], row['variant']
        key = f'trial:{target}:{variant}'
        text = (f'Individual prompt qualification trial target {target}, variant {variant}. '
                f'Instruction: {c.q.prompt(target, variant)} '
                f'Exact raw match {str(row["exact_raw"]).lower()}, verified stop {str(row["stop_verified"]).lower()}; '
                f'{row["completion_tokens"]} completion tokens, {row["elapsed_ms"]} milliseconds. Client observation only, admission HOLD.')
        views[key] = {'receipt_sha256':rid, 'selector':key, 'text':text, 'context_sha256':hashlib.sha256(text.encode()).hexdigest()}
    return c.q.canonical({'schema':'fleet.derived_receipt_context.v1','receipt_sha256':rid,'canonical_receipt_sha256':bridge.sha(c.q.canonical(doc)),'views':views,'independent_source_authentication':False,'admission':'HOLD'})


def verify(raw, derived, expected_sha):
    if len(derived)>32768 or bridge.sha(derived)!=expected_sha or derived!=derive(raw):
        raise ValueError('derived_context_mismatch')
    return json.loads(derived)


def evaluate(raw, derived, derived_sha, model, packed_binary, packed_hash, index_bytes, index_hash, root, sg_binary, sg_hash):
    info = verify(raw,derived,derived_sha)
    binary = bridge.index.idx.checked_binary(packed_binary,packed_hash)
    docs = {k:v['text'] for k,v in info['views'].items()}
    vectors,ids,queries = bridge.packed.quant.encoder.run(model, return_vectors=True, documents=docs, queries=QUERIES)
    rank = bridge.packed.evaluate(vectors,ids,queries,binary)
    recovered, lookup = bridge.index.lookup(index_bytes,index_hash,root,info['receipt_sha256'],sg_binary,sg_hash)
    if derive(recovered)!=derived or recovered!=c.q.canonical(c.parse(raw)):
        raise ValueError('evidence_readback_mismatch')
    rows = []
    for case in rank['results']['6']['cases']:
        key = case['ranked_document_ids'][0]
        view = info['views'][key]
        rows.append({'query':case['query'],'selected_view':key,'expected_top1':case['reranked_top1'],'expected_top3':case['reranked_top3'],'context_sha256':view['context_sha256'],'receipt_sha256':view['receipt_sha256']})
    return {'schema':'fleet.derived_context_benchmark.v1','source':'one_validated_client_receipt','distinct_receipts':1,'views':len(docs),'queries':len(rows),'native_python_order_parity':rank['native_python_order_parity'],'top1':sum(r['expected_top1'] for r in rows),'top3':sum(r['expected_top3'] for r in rows),'batches_decoded_for_shared_receipt':lookup['batches_decoded'],'canonical_readback_verified':True,'derived_context_sha256':derived_sha,'independent_source_authentication':False,'promotion_authorized':False,'admission':'HOLD','rows':rows}
