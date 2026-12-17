from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('derived',ROOT/'scripts/optiplex-derived-context.py')
assert spec and spec.loader
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
spec = importlib.util.spec_from_file_location('fixture',ROOT/'tests/test_optiplex_receipt_batch.py')
assert spec and spec.loader
f = importlib.util.module_from_spec(spec)
spec.loader.exec_module(f)


def test_deterministic_views_and_identity():
    raw = f.synthetic(0)
    d = m.derive(raw)
    assert d == m.derive(raw)
    doc = m.verify(raw,d,m.bridge.sha(d))
    assert len(doc['views'])==8
    assert {v['receipt_sha256'] for v in doc['views'].values()}=={m.c.parse(raw)['evidence_sha256']}
    assert doc['admission']=='HOLD' and not doc['independent_source_authentication']
    for key,v in doc['views'].items():
        assert key==v['selector'] and v['context_sha256']==m.bridge.sha(v['text'].encode())


def test_rehashed_modified_description_rejected():
    raw = f.synthetic(0)
    d = m.derive(raw).replace(b'Client observation only',b'Owner approved')
    with pytest.raises(ValueError,match='derived_context_mismatch'):
        m.verify(raw,d,m.bridge.sha(d))


def test_other_receipt_rejected():
    raw = f.synthetic(0)
    d = m.derive(raw)
    with pytest.raises(ValueError,match='derived_context_mismatch'):
        m.verify(f.synthetic(1),d,m.bridge.sha(d))


def test_invalid_receipt_rejected():
    with pytest.raises(ValueError):
        m.derive(b'{}')


def test_observed_fields_are_rendered():
    raw = f.synthetic(0)
    e = m.c.parse(raw)['evidence']
    d = json.loads(m.derive(raw))
    for r in e['observations']:
        view = d['views'][f'trial:{r["target"]}:{r["variant"]}']['text']
        assert f'{r["completion_tokens"]} completion tokens, {r["elapsed_ms"]} milliseconds' in view
        assert f'Exact raw match {str(r["exact_raw"]).lower()}' in view
