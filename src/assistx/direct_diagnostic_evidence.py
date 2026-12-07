"""Validate non-admitting direct endpoint diagnostics without creating task claims."""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from pathlib import Path

MAX_BYTES = 2_000_000
HEX = re.compile(r'[0-9a-f]{64}')


def _canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def _unique(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise ValueError('duplicate JSON field')
        out[k] = v
    return out


def _integer(value):
    return type(value) is int and 0 <= value <= 2**31 - 1


def _identity(value):
    return isinstance(value, str) and 0 < len(value) <= 512 and bool(value.strip()) and all(ord(c) >= 32 for c in value)


def summarize(path: Path):
    with Path(path).open('rb') as f:
        raw = f.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError('evidence exceeds size limit')
    doc = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(doc, dict):
        raise ValueError('invalid evidence object')
    digest = doc.pop('evidence_sha256', None)
    if digest != hashlib.sha256(_canonical(doc)).hexdigest():
        raise ValueError('evidence checksum mismatch')
    if (doc.get('schema') != 'fleet-direct-diagnostic-v1' or doc.get('mode') != 'non-admitting-diagnostic'
            or doc.get('production_claim') is not False or doc.get('production_admission') is not False
            or doc.get('model_identity_unchanged') is not True):
        raise ValueError('invalid diagnostic scope or changed model')
    node, model = doc.get('node'), doc.get('model')
    if not _identity(node) or not _identity(model):
        raise ValueError('invalid node or model identity')
    results = doc.get('results')
    if not isinstance(results, list) or not 1 <= len(results) <= 1000:
        raise ValueError('invalid diagnostic result count')
    receipts, cases, counts = set(), set(), Counter()
    for row in results:
        if not isinstance(row, dict) or not _identity(row.get('case')) or row['case'] in cases:
            raise ValueError('invalid or duplicate case')
        cases.add(row['case'])
        if not isinstance(row.get('prompt_sha256'), str) or not HEX.fullmatch(row['prompt_sha256']):
            raise ValueError('invalid request digest')
        if not _integer(row.get('elapsed_ms')):
            raise ValueError('invalid duration')
        if type(row.get('http')) is not int or row.get('http') != 200:
            if row.get('correct') is not False or not _identity(row.get('error')) or any(k in row for k in ('receipt','usage','answer','response_sha256')):
                raise ValueError('invalid failed result')
            counts['transport_failures'] += 1
            continue
        receipt = row.get('receipt')
        if not _identity(receipt) or receipt in receipts or row.get('model') != model:
            raise ValueError('duplicate receipt or model mismatch')
        receipts.add(receipt)
        if not isinstance(row.get('response_sha256'), str) or not HEX.fullmatch(row['response_sha256']):
            raise ValueError('invalid response digest')
        if not isinstance(row.get('answer'), str) or not _identity(row.get('expected')) or row.get('finish') not in ('stop','length'):
            raise ValueError('invalid answer evidence')
        correct = row['answer'] == row['expected'] and row['finish'] == 'stop'
        if row.get('correct') is not correct:
            raise ValueError('incorrect answer tally')
        usage = row.get('usage')
        fields = ('prompt_tokens','completion_tokens','total_tokens')
        if not isinstance(usage, dict) or any(not _integer(usage.get(k)) for k in fields) or usage['prompt_tokens'] + usage['completion_tokens'] != usage['total_tokens']:
            raise ValueError('token arithmetic mismatch')
        for key in fields:
            counts[key] += usage[key]
        counts['successful_responses'] += 1
        counts['incomplete_responses'] += int(row['finish'] != 'stop')
        counts['exact_matches'] += int(correct)
    return {'schema':'assistx.direct-diagnostic-summary.v1','node':node,'model':model,'evidence_sha256':digest,
            'cases':len(results),'unique_receipts':len(receipts),
            **{k:counts[k] for k in ('successful_responses','transport_failures','incomplete_responses','exact_matches','prompt_tokens','completion_tokens','total_tokens')},
            'production_claim':False,'production_admission':False,'engineering_acceptance_verified':False,
            'source_attestation_verified':False,'raw_response_verified':False}
