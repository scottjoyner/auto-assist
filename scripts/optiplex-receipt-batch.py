#!/usr/bin/env python3
"""Lossless bounded normalization of same-profile historical receipts; not admission."""
from __future__ import annotations

import argparse
import gzip
import importlib.util
import json
from pathlib import Path

spec = importlib.util.spec_from_file_location('consumer', Path(__file__).with_name('optiplex-prompt-evidence-consumer.py'))
assert spec and spec.loader
c = importlib.util.module_from_spec(spec)
spec.loader.exec_module(c)
SCHEMA = 'fleet.prompt_receipt_batch.v1'
MAX_RECEIPTS = 32
MAX_BATCH_BYTES = MAX_RECEIPTS * c.MAX_BYTES
VARIABLE = {'started_utc', 'finished_utc', 'observations', 'summary'}
ROW_VARIABLE = ('response_sha256', 'completion_tokens', 'elapsed_ms', 'exact_trimmed', 'exact_raw', 'stop_verified')


def request_hash(target, variant):
    return c.q.digest({'model': c.q.capacity.MODEL, 'messages': [{'role': 'user', 'content': c.q.prompt(target, variant)}], 'max_tokens': c.q.MAX_TOKENS, 'temperature': 0, 'stream': False})


def encode(raws):
    if not 1 <= len(raws) <= MAX_RECEIPTS:
        raise ValueError('batch_count')
    context = None
    entries = {}
    responses = set()
    for raw in raws:
        d = c.parse(raw)
        rid = d['evidence_sha256']
        if rid in entries:
            continue
        e = d['evidence']
        shared = {k: v for k, v in e.items() if k not in VARIABLE}
        if context is None:
            context = shared
        if context != shared:
            raise ValueError('context_mismatch')
        rows = []
        for row in e['observations']:
            if row['response_sha256'] in responses:
                raise ValueError('duplicate_response')
            responses.add(row['response_sha256'])
            rows.append([row[k] for k in ROW_VARIABLE])
        entries[rid] = [e['started_utc'], e['finished_utc'], rows]
    payload = {'schema': SCHEMA, 'context': context, 'receipts': entries}
    return c.q.canonical({'batch': payload, 'batch_sha256': c.q.digest(payload)})


def decode(raw):
    if len(raw) > MAX_BATCH_BYTES:
        raise ValueError('batch_size')
    d = json.loads(raw, object_pairs_hook=c.unique_pairs, parse_constant=c.reject_constant)
    if not isinstance(d, dict) or set(d) != {'batch', 'batch_sha256'}:
        raise ValueError('batch_envelope')
    b = d['batch']
    if not isinstance(b, dict) or set(b) != {'schema', 'context', 'receipts'} or b['schema'] != SCHEMA or c.q.digest(b) != d['batch_sha256']:
        raise ValueError('batch_integrity')
    shared, entries = b['context'], b['receipts']
    if not isinstance(shared, dict) or set(shared) != c.FIELDS - VARIABLE or not isinstance(entries, dict) or not 1 <= len(entries) <= MAX_RECEIPTS:
        raise ValueError('batch_shape')
    result = []
    for rid, entry in sorted(entries.items()):
        if not isinstance(entry, list) or len(entry) != 3 or not isinstance(entry[2], list) or len(entry[2]) != len(c.q.CASES):
            raise ValueError('entry_shape')
        started, finished, compact = entry
        rows = []
        for (target, variant), values in zip(c.q.CASES, compact, strict=True):
            if not isinstance(values, list) or len(values) != len(ROW_VARIABLE):
                raise ValueError('row_shape')
            rows.append({'target': target, 'variant': variant, 'request_sha256': request_hash(target, variant), **dict(zip(ROW_VARIABLE, values, strict=True))})
        e = {**shared, 'started_utc': started, 'finished_utc': finished, 'observations': rows, 'summary': c.q.summarize(rows)}
        reconstructed = c.q.canonical({'evidence': e, 'evidence_sha256': rid})
        c.parse(reconstructed)
        result.append(reconstructed)
    if encode(result) != c.q.canonical(d):
        raise ValueError('batch_roundtrip')
    return result


def measure(raws):
    batch = encode(raws)
    recovered = decode(batch)
    originals = sorted({c.q.canonical(c.parse(r)) for r in raws})
    if sorted(recovered) != originals:
        raise ValueError('canonical_parity')
    return {'input_count': len(raws), 'unique_receipts': len(recovered), 'canonical_bytes': sum(map(len, originals)), 'individual_gzip_bytes': sum(len(gzip.compress(x, mtime=0)) for x in originals), 'batch_bytes': len(batch), 'batch_gzip_bytes': len(gzip.compress(batch, mtime=0)), 'batch_sha256': c.q.digest(json.loads(batch)['batch']), 'canonical_parity': True, 'source_authenticated': False, 'admission': 'HOLD'}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('receipts', nargs='+', type=Path)
    a = p.parse_args()
    if len(a.receipts) > MAX_RECEIPTS:
        raise ValueError('batch_count')
    raws = []
    for path in a.receipts:
        with path.open('rb') as f:
            raws.append(f.read(c.MAX_BYTES+1))
    print(json.dumps(measure(raws), sort_keys=True))
    return 2


if __name__ == '__main__':
    raise SystemExit(main())
