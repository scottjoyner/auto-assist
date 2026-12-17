#!/usr/bin/env python3
"""Validate and rank historical prompt observations; never grants admission."""
from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import sqlite3

SPEC = importlib.util.spec_from_file_location('prompt_qualification', Path(__file__).with_name('optiplex-prompt-qualification.py'))
assert SPEC and SPEC.loader
q = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(q)
MAX_BYTES = 32768
HEX = re.compile(r'[0-9a-f]{64}')
MIN_RECEIPTS = 10
FIELDS = {'schema', 'source', 'host', 'model', 'runtime_build', 'artifact_sha256', 'started_utc', 'finished_utc', 'budget_tokens_per_request', 'observations', 'summary', 'admission', 'approved_parallel_slots', 'owner_approval_verified', 'reasoning_accuracy_verified'}
ROW_FIELDS = {'target', 'variant', 'request_sha256', 'response_sha256', 'completion_tokens', 'elapsed_ms', 'exact_trimmed', 'exact_raw', 'stop_verified'}


def unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate_key')
        result[key] = value
    return result


def reject_constant(_):
    raise ValueError('nonfinite_number')


def parse(raw):
    if len(raw) > MAX_BYTES:
        raise ValueError('receipt_too_large')
    doc = json.loads(raw, object_pairs_hook=unique_pairs, parse_constant=reject_constant)
    if not isinstance(doc, dict) or set(doc) != {'evidence', 'evidence_sha256'}:
        raise ValueError('envelope_shape')
    e = doc['evidence']
    if not isinstance(e, dict) or set(e) != FIELDS or q.digest(e) != doc['evidence_sha256']:
        raise ValueError('evidence_shape_or_digest')
    expected = {'schema': q.SCHEMA, 'source': 'host_local_client_observation', 'host': q.capacity.HOST, 'model': q.capacity.MODEL, 'runtime_build': q.capacity.BUILD, 'artifact_sha256': q.capacity.FINGERPRINT, 'budget_tokens_per_request': q.MAX_TOKENS, 'admission': 'HOLD'}
    if any(e[k] != v or type(e[k]) is not type(v) for k, v in expected.items()):
        raise ValueError('identity_or_authority')
    if type(e['approved_parallel_slots']) is not int or e['approved_parallel_slots'] != 0 or e['owner_approval_verified'] is not False or e['reasoning_accuracy_verified'] is not False:
        raise ValueError('authority_claim')
    started, finished = (datetime.fromisoformat(e[k]) for k in ('started_utc', 'finished_utc'))
    if started.tzinfo is None or finished.tzinfo is None or finished < started:
        raise ValueError('timestamp_order')
    rows = e['observations']
    if not isinstance(rows, list) or len(rows) != len(q.CASES):
        raise ValueError('case_count')
    for row, (target, variant) in zip(rows, q.CASES, strict=True):
        if not isinstance(row, dict) or set(row) != ROW_FIELDS or (row['target'], row['variant']) != (target, variant):
            raise ValueError('case_identity')
        payload = {'model': q.capacity.MODEL, 'messages': [{'role': 'user', 'content': q.prompt(target, variant)}], 'max_tokens': q.MAX_TOKENS, 'temperature': 0, 'stream': False}
        if row['request_sha256'] != q.digest(payload) or not isinstance(row['response_sha256'], str) or not HEX.fullmatch(row['response_sha256']):
            raise ValueError('request_or_response_fingerprint')
        if type(row['completion_tokens']) is not int or not 1 <= row['completion_tokens'] <= q.MAX_TOKENS or type(row['elapsed_ms']) is not int or row['elapsed_ms'] < 0:
            raise ValueError('measurement_range')
        if any(type(row[k]) is not bool for k in ('exact_raw', 'exact_trimmed', 'stop_verified')) or (row['exact_raw'] and not row['exact_trimmed']):
            raise ValueError('measurement_consistency')
    if q.canonical(e['summary']) != q.canonical(q.summarize(rows)):
        raise ValueError('summary_mismatch')
    return doc


def init(db):
    db.execute('CREATE TABLE IF NOT EXISTS prompt_receipts (digest TEXT PRIMARY KEY, payload BLOB NOT NULL)')


def ingest(db, raw):
    doc = parse(raw)
    payload = q.canonical(doc)
    receipt_id = doc['evidence_sha256']
    with db:
        existing = db.execute('SELECT payload FROM prompt_receipts WHERE digest=?', (receipt_id,)).fetchone()
        if existing is not None:
            if existing[0] != payload:
                raise ValueError('ledger_conflict')
            return False
        db.execute('INSERT INTO prompt_receipts VALUES (?,?)', (receipt_id, payload))
    return True


def rank(db):
    records = [parse(row[0]) for row in db.execute('SELECT payload FROM prompt_receipts ORDER BY digest')]
    totals = {v: {'trials': 0, 'exact_raw': 0, 'exact_trimmed': 0, 'completion_tokens': 0, 'elapsed_ms': 0} for v in ('baseline', 'literal')}
    response_ids = set()
    for doc in records:
        for row in doc['evidence']['observations']:
            identity = row['response_sha256']
            if identity in response_ids:
                raise ValueError('duplicate_response_observation')
            response_ids.add(identity)
            t = totals[row['variant']]
            t['trials'] += 1
            t['exact_raw'] += int(row['exact_raw'] and row['stop_verified'])
            t['exact_trimmed'] += int(row['exact_trimmed'] and row['stop_verified'])
            t['completion_tokens'] += row['completion_tokens']
            t['elapsed_ms'] += row['elapsed_ms']
    ordered = sorted(totals, key=lambda v: (-totals[v]['exact_raw'], totals[v]['completion_tokens'], totals[v]['elapsed_ms'], v))
    return {'schema': 'fleet.prompt_ranking_observation.v1', 'source': 'untrusted_client_observations', 'receipt_count': len(records), 'receipt_ids': [x['evidence_sha256'] for x in records], 'profiles': totals, 'observed_order': ordered if records else [], 'minimum_receipts_for_review': MIN_RECEIPTS, 'sample_floor_met': len(records) >= MIN_RECEIPTS, 'promotion_authorized': False, 'admission': 'HOLD', 'approved_parallel_slots': 0, 'response_content_independently_verified': False}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('receipt', nargs='+', type=Path)
    args = p.parse_args(argv)
    with sqlite3.connect(':memory:') as db:
        init(db)
        for path in args.receipt:
            with path.open('rb') as f:
                ingest(db, f.read(MAX_BYTES + 1))
        result = rank(db)
    print(json.dumps({'ranking': result, 'ranking_sha256': q.digest(result)}, sort_keys=True))
    return 2


if __name__ == '__main__':
    raise SystemExit(main())
