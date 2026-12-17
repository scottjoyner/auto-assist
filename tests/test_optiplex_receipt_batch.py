from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('batch', ROOT/'scripts/optiplex-receipt-batch.py')
assert spec and spec.loader
b = importlib.util.module_from_spec(spec)
spec.loader.exec_module(b)
spec = importlib.util.spec_from_file_location('fixture', ROOT/'tests/test_optiplex_prompt_evidence_consumer.py')
assert spec and spec.loader
f = importlib.util.module_from_spec(spec)
spec.loader.exec_module(f)


def synthetic(i):
    e = f.fixture()
    for j, row in enumerate(e['observations']):
        row['response_sha256'] = b.c.q.digest(['synthetic', i, j])
    return f.encode(e)


def test_lossless_batch_and_order():
    raw = [synthetic(i) for i in range(10)]
    packed = b.encode(raw)
    assert b.encode(raw[::-1]) == packed
    assert sorted(b.decode(packed)) == sorted(raw)
    assert b.measure(raw)['unique_receipts'] == 10


def test_replay_deduplicated():
    raw = synthetic(0)
    assert b.encode([raw, raw]) == b.encode([raw])
    assert b.measure([raw, raw])['unique_receipts'] == 1


def test_distinct_receipt_with_repeated_responses_rejected():
    d = b.c.parse(synthetic(0))['evidence']
    raw = f.encode(d)
    d['finished_utc'] = '2026-12-17T00:00:02+00:00'
    with pytest.raises(ValueError, match='duplicate_response'):
        b.encode([raw, f.encode(d)])


@pytest.mark.parametrize('n', [0, 33])
def test_batch_count_bound(n):
    with pytest.raises(ValueError, match='batch_count'):
        b.encode([synthetic(0)] * n)


def test_tampering_with_rehashed_batch_rejected():
    d = json.loads(b.encode([synthetic(0)]))
    next(iter(d['batch']['receipts'].values()))[2][0][1] = 15
    d['batch_sha256'] = b.c.q.digest(d['batch'])
    with pytest.raises(ValueError):
        b.decode(b.c.q.canonical(d))


def test_extra_shared_field_rejected():
    d = json.loads(b.encode([synthetic(0)]))
    d['batch']['context']['extra'] = 1
    d['batch_sha256'] = b.c.q.digest(d['batch'])
    with pytest.raises(ValueError, match='batch_shape'):
        b.decode(b.c.q.canonical(d))


def test_duplicate_json_key_rejected():
    with pytest.raises(ValueError, match='duplicate_key'):
        b.decode(b'{"batch":{},"batch":{}}')


def test_batch_limit():
    with pytest.raises(ValueError, match='batch_size'):
        b.decode(b'x'*(b.MAX_BATCH_BYTES+1))
