from __future__ import annotations

import hashlib
import importlib.util
import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('idx', ROOT/'scripts/optiplex-receipt-index.py')
assert spec and spec.loader
idx = importlib.util.module_from_spec(spec)
spec.loader.exec_module(idx)
spec = importlib.util.spec_from_file_location('fixture', ROOT/'tests/test_optiplex_receipt_batch.py')
assert spec and spec.loader
f = importlib.util.module_from_spec(spec)
spec.loader.exec_module(f)


@pytest.mark.parametrize('name', ['../other', '/tmp', '.', 'a/b', ''])
def test_path_boundary(tmp_path, name):
    with pytest.raises(ValueError):
        idx.child(tmp_path, name)


def test_index_hash_rejected_before_io(tmp_path):
    with pytest.raises(ValueError, match='index_hash_mismatch'):
        idx.lookup(b'{}', '0'*64, tmp_path, '0'*64, tmp_path/'missing', '0'*64)


def test_native_selective_lookup(tmp_path, monkeypatch):
    path = os.environ.get('SENSORGRAFT_TEST_BINARY')
    if not path:
        pytest.skip('explicit native binary required')
    binary = Path(path)
    with binary.open('rb') as stream:
        h = hashlib.file_digest(stream, 'sha256').hexdigest()
    raw = f.synthetic(0)
    idx.adapter.persist([raw], tmp_path/'first', binary, h)
    idx.adapter.persist([f.synthetic(i) for i in range(1, 11)], tmp_path/'second', binary, h)
    index = idx.build(tmp_path, ['first', 'second'], binary, h)
    calls = []
    original = idx.read_batch
    def track(root, name, entry, binary):
        calls.append(name)
        return original(root, name, entry, binary)
    monkeypatch.setattr(idx, 'read_batch', track)
    rid = idx.c.parse(raw)['evidence_sha256']
    restored, result = idx.lookup(index, idx.adapter.single.sha(index), tmp_path, rid, binary, h)
    assert restored == raw and calls == ['first']
    assert result['indexed_receipts'] == 11 and result['batches_decoded'] == 1
    assert result['admission'] == 'HOLD'
    with pytest.raises(ValueError, match='receipt_not_found'):
        idx.lookup(index, idx.adapter.single.sha(index), tmp_path, '0'*64, binary, h)
    assert calls == ['first']
    idx.adapter.persist([raw], tmp_path/'overlap', binary, h)
    with pytest.raises(ValueError, match='overlapping_receipt'):
        idx.build(tmp_path, ['first', 'overlap'], binary, h)
    journal = tmp_path/'first'/'batch.sgj'
    journal.write_bytes(journal.read_bytes()+b'x')
    with pytest.raises(ValueError, match='journal_hash_mismatch'):
        idx.lookup(index, idx.adapter.single.sha(index), tmp_path, rid, binary, h)
