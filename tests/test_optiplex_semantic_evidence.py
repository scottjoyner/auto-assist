from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

spec=importlib.util.spec_from_file_location('bridge',Path(__file__).resolve().parents[1]/'scripts/optiplex-semantic-evidence.py')
assert spec and spec.loader
b=importlib.util.module_from_spec(spec)
spec.loader.exec_module(b)


def fixture():
    synthetic=[f'{i+1:064x}' for i in range(32)]
    doc={'schema':b.index.idx.SCHEMA,'admission':'HOLD','batches':{'actual':{'batch_sha256':'1'*64,'journal_sha256':'2'*64,'receipt_count':1},'synthetic32':{'batch_sha256':'3'*64,'journal_sha256':'4'*64,'receipt_count':32}},'receipts':{b.LIVE:'actual',**dict.fromkeys(synthetic,'synthetic32')}}
    raw=b.index.encode(doc)
    bindings=b.build_bindings(raw)
    return raw,bindings


def test_deterministic_binding_and_provenance():
    raw,bindings=fixture()
    d=b.verify_bindings(bindings,b.sha(bindings),raw,b.sha(raw))
    assert d['prompt']['receipt_sha256']==b.LIVE
    assert sum(x['provenance']=='live_observation' for x in d.values())==1
    assert len({x['receipt_sha256'] for x in d.values()})==12


def test_hash_and_rehashed_tamper():
    raw,bindings=fixture()
    with pytest.raises(ValueError,match='binding_or_index_hash'):
        b.verify_bindings(bindings,'0'*64,raw,b.sha(raw))
    changed=bindings.replace(b'synthetic_fixture_binding',b'live_observation')
    with pytest.raises(ValueError,match='binding_contract'):
        b.verify_bindings(changed,b.sha(changed),raw,b.sha(raw))


def test_synthetic_top_is_not_silently_replaced():
    raw,bindings=fixture()
    d=b.verify_bindings(bindings,b.sha(bindings),raw,b.sha(raw))
    assert b.select(['storage','prompt'],d) is None
    assert b.select(['storage','prompt'],d,allow_synthetic=True)['provenance']=='synthetic_fixture_binding'
    assert b.select(['prompt','storage'],d)['receipt_sha256']==b.LIVE


def test_block_before_lookup(monkeypatch):
    raw,bindings=fixture()
    d=b.verify_bindings(bindings,b.sha(bindings),raw,b.sha(raw))
    def forbidden(*args):
        pytest.fail('synthetic top must not read a journal')
    monkeypatch.setattr(b.index,'lookup',forbidden)
    r=b.retrieve(['storage','prompt'],d,raw,b.sha(raw),None,None,None)
    assert r['batches_decoded']==0 and r['admission']=='HOLD'


@pytest.mark.parametrize('order',[[],['unknown'],['prompt','prompt']])
def test_bad_candidates(order):
    raw,bindings=fixture()
    d=b.verify_bindings(bindings,b.sha(bindings),raw,b.sha(raw))
    with pytest.raises(ValueError,match='candidate_contract'):
        b.select(order,d)
