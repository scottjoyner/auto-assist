from __future__ import annotations

import hashlib
import importlib.util
import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('binary_index', ROOT/'scripts/optiplex-binary-index.py')
assert spec and spec.loader
b = importlib.util.module_from_spec(spec)
spec.loader.exec_module(b)
spec = importlib.util.spec_from_file_location('fixture', ROOT/'tests/test_optiplex_receipt_batch.py')
assert spec and spec.loader
f = importlib.util.module_from_spec(spec)
spec.loader.exec_module(f)


def fixture():
    return {'schema':b.idx.SCHEMA,'admission':'HOLD','batches':{'a':{'batch_sha256':'1'*64,'journal_sha256':'2'*64,'receipt_count':1},'b':{'batch_sha256':'3'*64,'journal_sha256':'4'*64,'receipt_count':1}},'receipts':{'5'*64:'a','6'*64:'b'}}


def test_canonical_roundtrip():
    d = fixture()
    raw = b.encode(d)
    assert b.decode(raw) == d
    assert len(raw) < len(b.idx.c.q.canonical(d))
    d['batches'] = dict(reversed(list(d['batches'].items())))
    assert b.encode(d) == raw


@pytest.mark.parametrize('mutation', ['truncated','extra','magic','bad_id','duplicate_digest','unsorted_rows'])
def test_malformed_binary(mutation):
    raw = b.encode(fixture())
    if mutation == 'truncated':
        raw = raw[:-1]
    elif mutation == 'extra':
        raw += b'x'
    elif mutation == 'magic':
        raw = b'x'+raw[1:]
    elif mutation == 'bad_id':
        raw = raw[:-1]+b'\xff'
    elif mutation == 'duplicate_digest':
        raw = raw[:-33]+raw[-66:-34]+raw[-1:]
    else:
        raw = raw[:-66]+raw[-33:]+raw[-66:-33]
    with pytest.raises(ValueError):
        b.decode(raw)


def test_count_mismatch():
    d = fixture()
    d['batches']['a']['receipt_count'] = 2
    with pytest.raises(ValueError,match='count_mismatch'):
        b.encode(d)


def test_bad_hash_before_io(tmp_path):
    with pytest.raises(ValueError,match='binary_hash_mismatch'):
        b.lookup(b.encode(fixture()),'0'*64,tmp_path,'5'*64,tmp_path/'missing','0'*64)


def test_native_lookup(tmp_path):
    path = os.environ.get('SENSORGRAFT_TEST_BINARY')
    if not path:
        pytest.skip('explicit native CLI required')
    binary = Path(path)
    with binary.open('rb') as stream:
        h = hashlib.file_digest(stream,'sha256').hexdigest()
    raw = f.synthetic(0)
    b.idx.adapter.persist([raw],tmp_path/'a',binary,h)
    b.idx.adapter.persist([f.synthetic(1)],tmp_path/'b',binary,h)
    doc = b.idx.build(tmp_path,['a','b'],binary,h)
    import json
    packed = b.encode(json.loads(doc))
    rid = b.idx.c.parse(raw)['evidence_sha256']
    recovered, result = b.lookup(packed,hashlib.sha256(packed).hexdigest(),tmp_path,rid,binary,h)
    assert recovered == raw and result['batches_decoded'] == 1
