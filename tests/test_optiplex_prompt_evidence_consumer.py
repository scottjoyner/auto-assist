from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sqlite3

import pytest

spec = importlib.util.spec_from_file_location('consumer', Path(__file__).resolve().parents[1] / 'scripts/optiplex-prompt-evidence-consumer.py')
assert spec and spec.loader
c = importlib.util.module_from_spec(spec)
spec.loader.exec_module(c)
q = c.q


def fixture():
    rows = []
    for target, variant in q.CASES:
        p = {'model': q.capacity.MODEL, 'messages': [{'role': 'user', 'content': q.prompt(target, variant)}], 'max_tokens': q.MAX_TOKENS, 'temperature': 0, 'stream': False}
        rows.append({'target': target, 'variant': variant, 'request_sha256': q.digest(p), 'response_sha256': q.digest([target, variant]), 'completion_tokens': 2, 'elapsed_ms': 100, 'exact_trimmed': variant == 'literal', 'exact_raw': variant == 'literal', 'stop_verified': True})
    return {'schema': q.SCHEMA, 'source': 'host_local_client_observation', 'host': q.capacity.HOST, 'model': q.capacity.MODEL, 'runtime_build': q.capacity.BUILD, 'artifact_sha256': q.capacity.FINGERPRINT, 'started_utc': '2026-12-17T00:00:00+00:00', 'finished_utc': '2026-12-17T00:00:01+00:00', 'budget_tokens_per_request': 16, 'observations': rows, 'summary': q.summarize(rows), 'admission': 'HOLD', 'approved_parallel_slots': 0, 'owner_approval_verified': False, 'reasoning_accuracy_verified': False}


def encode(e):
    return q.canonical({'evidence': e, 'evidence_sha256': q.digest(e)})


def test_idempotent_ingest_and_ranking():
    with sqlite3.connect(':memory:') as db:
        c.init(db)
        raw = encode(fixture())
        assert c.ingest(db, raw)
        assert not c.ingest(db, raw)
        r = c.rank(db)
        assert r['receipt_count'] == 1 and r['observed_order'] == ['literal', 'baseline']
        assert r['profiles']['literal']['exact_raw'] == 3
        assert not r['sample_floor_met'] and not r['promotion_authorized']
        assert not r['response_content_independently_verified'] and r['admission'] == 'HOLD'


@pytest.mark.parametrize('field,value', [('admission', 'APPROVED'), ('approved_parallel_slots', 1), ('owner_approval_verified', True), ('reasoning_accuracy_verified', True), ('model', 'wrong'), ('budget_tokens_per_request', 17), ('finished_utc', '2025-01-01T00:00:00+00:00')])
def test_rehashed_invalid_receipt_rejected(field, value):
    e = fixture()
    e[field] = value
    with pytest.raises(ValueError):
        c.parse(encode(e))


@pytest.mark.parametrize('field,value', [('completion_tokens', 17), ('completion_tokens', True), ('elapsed_ms', -1), ('request_sha256', '0' * 64), ('response_sha256', 'bad'), ('exact_raw', 1), ('target', 'WRONG')])
def test_invalid_row_rejected(field, value):
    e = fixture()
    e['observations'][0][field] = value
    e['summary'] = q.summarize(e['observations'])
    with pytest.raises(ValueError):
        c.parse(encode(e))


def test_summary_not_trusted():
    e = fixture()
    e['summary']['baseline']['exact_raw'] = 3
    with pytest.raises(ValueError, match='summary_mismatch'):
        c.parse(encode(e))


def test_wrong_digest_and_duplicate_keys():
    d = json.loads(encode(fixture()))
    d['evidence_sha256'] = '0' * 64
    with pytest.raises(ValueError):
        c.parse(q.canonical(d))
    with pytest.raises(ValueError, match='duplicate_key'):
        c.parse(b'{"evidence":{},"evidence":{}}')


def test_duplicate_response_cannot_inflate_ranking():
    e = fixture()
    with sqlite3.connect(':memory:') as db:
        c.init(db)
        c.ingest(db, encode(e))
        e['finished_utc'] = '2026-12-17T00:00:02+00:00'
        c.ingest(db, encode(e))
        with pytest.raises(ValueError, match='duplicate_response_observation'):
            c.rank(db)


def test_empty_ledger_has_no_rank():
    with sqlite3.connect(':memory:') as db:
        c.init(db)
        assert c.rank(db)['observed_order'] == []
