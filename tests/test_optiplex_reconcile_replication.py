from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT=Path(__file__).resolve().parents[1]

def load(name,path):
    spec=importlib.util.spec_from_file_location(name,path)
    assert spec and spec.loader
    m=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m

m=load('reconcile',ROOT/'scripts/optiplex-reconcile-replication.py')
f=load('fake',ROOT/'tests/test_optiplex_replication_runner.py')


def complete(path):
    f.execute(path,f.Fake())
    return path


def test_complete_synthetic_excluded(tmp_path):
    p=complete(tmp_path/'run')
    r=m.reconcile(p)
    assert r['status']=='SYNTHETIC_EXCLUDED' and r['verified_files']==29
    assert r['verified_complete'] and not r['eligible_receipts']
    assert m.reconcile(p)==r


def test_partial_excluded(tmp_path):
    p=tmp_path/'run'
    f.execute(p,f.Fake(fail=8))
    r=m.reconcile(p)
    assert r['status']=='INCOMPLETE_EXCLUDED' and not r['eligible_receipts']


def test_missing_observation(tmp_path):
    p=complete(tmp_path/'run')
    (p/'observation-01.json').rename(p/'preserved.json')
    with pytest.raises(ValueError,match='missing_or_nonregular'):
        m.reconcile(p)


def test_modified_observation(tmp_path):
    p=complete(tmp_path/'run')
    path=p/'observation-01.json'
    d,_=m.read(p,path.name)
    d['observation']['completion_tokens']=3
    path.write_bytes(m.q.canonical(d)+b'\n')
    with pytest.raises(ValueError,match='observation_mismatch'):
        m.reconcile(p)


def test_unexpected_file(tmp_path):
    p=complete(tmp_path/'run')
    (p/'extra.json').write_text('{}')
    with pytest.raises(ValueError,match='unexpected_evidence_file'):
        m.reconcile(p)


def test_symlink_rejected(tmp_path):
    p=complete(tmp_path/'run')
    path=p/'observation-01.json'
    path.rename(tmp_path/'preserved.json')
    path.symlink_to(tmp_path/'preserved.json')
    with pytest.raises(ValueError,match='missing_or_nonregular'):
        m.reconcile(p)
