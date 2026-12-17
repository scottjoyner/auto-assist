from __future__ import annotations

import base64
import gzip
import hashlib
import importlib.util
import os
from pathlib import Path

import pytest

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('adapter',ROOT/'scripts/optiplex-sensorgraft-receipt.py')
assert spec and spec.loader
a=importlib.util.module_from_spec(spec)
spec.loader.exec_module(a)
spec=importlib.util.spec_from_file_location('fixture',ROOT/'tests/test_optiplex_prompt_evidence_consumer.py')
assert spec and spec.loader
fixture=importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)


def raw():
    return fixture.encode(fixture.fixture())


def test_deterministic_roundtrip():
    n=a.pack(raw())
    assert n==a.pack(raw())
    assert a.unpack(n)==raw()


@pytest.mark.parametrize('key,value',[('canonical_bytes',0),('canonical_sha256','0'*64),('receipt_sha256','0'*64),('source_authenticated',True),('admission','APPROVED'),('compressed_receipt','!'),('compressed_bytes',0)])
def test_corruption_rejected(key,value):
    n=a.pack(raw())
    n['properties'][key]=value
    with pytest.raises(ValueError):
        a.unpack(n)


def test_concatenated_gzip_rejected():
    n=a.pack(raw())
    p=n['properties']
    data=base64.b64decode(p['compressed_receipt'])+gzip.compress(b'x',mtime=0)
    p['compressed_receipt']=base64.b64encode(data).decode()
    p['compressed_bytes']=len(data)
    with pytest.raises(ValueError):
        a.unpack(n)


def test_expansion_limit():
    n=a.pack(raw())
    p=n['properties']
    data=gzip.compress(b'x'*(a.c.MAX_BYTES+1),mtime=0)
    p['compressed_receipt']=base64.b64encode(data).decode()
    p['compressed_bytes']=len(data)
    with pytest.raises(ValueError):
        a.unpack(n)


def test_binary_hash_mismatch_before_write(tmp_path):
    b=tmp_path/'binary'
    b.write_bytes(b'x')
    dest=tmp_path/'new'
    with pytest.raises(ValueError,match='binary_hash_mismatch'):
        a.persist(raw(),dest,b,'0'*64)
    assert not dest.exists()


def test_existing_directory_not_modified(tmp_path):
    b=tmp_path/'binary'
    b.write_bytes(b'x')
    dest=tmp_path/'existing'
    dest.mkdir()
    marker=dest/'marker'
    marker.write_bytes(b'keep')
    with pytest.raises(FileExistsError):
        a.persist(raw(),dest,b,hashlib.sha256(b'x').hexdigest())
    assert marker.read_bytes()==b'keep'


def test_native_isolated_journal(tmp_path):
    binary=os.environ.get('SENSORGRAFT_TEST_BINARY')
    if not binary:
        pytest.skip('explicit native CLI required')
    b=Path(binary)
    with b.open('rb') as f:
        h=hashlib.file_digest(f,'sha256').hexdigest()
    dest=tmp_path/'native'
    r=a.persist(raw(),dest,b,h)
    assert r['readback_verified'] and r['admission']=='HOLD'
    assert r['journal_sha256']==a.sha((dest/'receipt.sgj').read_bytes())
    with pytest.raises(FileExistsError):
        a.persist(raw(),dest,b,h)


def test_valid_alternate_gzip_encoding():
    n = a.pack(raw())
    p = n['properties']
    data = gzip.compress(raw(), compresslevel=1, mtime=123)
    p['compressed_receipt'] = base64.b64encode(data).decode()
    p['compressed_bytes'] = len(data)
    assert a.unpack(n) == raw()
