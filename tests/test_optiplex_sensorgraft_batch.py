from __future__ import annotations

import hashlib
import importlib.util
import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('adapter', ROOT/'scripts/optiplex-sensorgraft-batch.py')
assert spec and spec.loader
a = importlib.util.module_from_spec(spec)
spec.loader.exec_module(a)
spec = importlib.util.spec_from_file_location('fixture', ROOT/'tests/test_optiplex_receipt_batch.py')
assert spec and spec.loader
f = importlib.util.module_from_spec(spec)
spec.loader.exec_module(f)


def test_roundtrip_32():
    raws = [f.synthetic(i) for i in range(32)]
    assert sorted(a.unpack(a.pack(raws))) == sorted(raws)


def test_duplicate_inputs():
    raw = f.synthetic(0)
    assert a.pack([raw]*10) == a.pack([raw])


@pytest.mark.parametrize('field,value', [('batch_sha256','0'*64), ('payload_sha256','0'*64), ('receipt_count',2), ('payload_bytes',0), ('compressed_bytes',0), ('payload','!'), ('source_authenticated',True), ('admission','APPROVED')])
def test_bad_property(field,value):
    node = a.pack([f.synthetic(0)])
    node['properties'][field] = value
    with pytest.raises(ValueError):
        a.unpack(node)


def test_existing_destination(tmp_path):
    b = tmp_path/'binary'
    b.write_bytes(b'x')
    dest = tmp_path/'existing'
    dest.mkdir()
    marker = dest/'marker'
    marker.write_bytes(b'keep')
    with pytest.raises(FileExistsError):
        a.persist([f.synthetic(0)],dest,b,hashlib.sha256(b'x').hexdigest())
    assert marker.read_bytes() == b'keep'


def test_native_batch(tmp_path):
    path = os.environ.get('SENSORGRAFT_TEST_BINARY')
    if not path:
        pytest.skip('explicit native binary required')
    b = Path(path)
    with b.open('rb') as stream:
        h = hashlib.file_digest(stream,'sha256').hexdigest()
    dest = tmp_path/'batch'
    result = a.persist([f.synthetic(i) for i in range(10)],dest,b,h)
    assert result['receipt_count'] == 10 and result['readback_verified']
    assert result['admission'] == 'HOLD'
    assert result['journal_sha256'] == a.single.sha((dest/'batch.sgj').read_bytes())
