from __future__ import annotations

from collections import Counter
import importlib.util
from pathlib import Path

import pytest

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('replication',ROOT/'scripts/optiplex-counterbalanced-replication.py')
assert spec and spec.loader
m=importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
spec=importlib.util.spec_from_file_location('fixture',ROOT/'tests/test_optiplex_receipt_batch.py')
assert spec and spec.loader
f=importlib.util.module_from_spec(spec)
spec.loader.exec_module(f)


def pair():
    return [m.block_witness(f.synthetic(i),i,[list(x) for x in order],synthetic=True) for i,order in enumerate(m.ORDERS)]


def test_counterbalance():
    a,b=m.ORDERS
    assert b==tuple(reversed(a))
    assert Counter(a+b)=={x:2 for x in a}
    for target in ('OK','YES','NO'):
        first=[next(v for t,v in order if t==target) for order in m.ORDERS]
        assert set(first)=={'baseline','literal'}
    p=m.plan()['plan']
    assert p['max_requests']==12 and p['max_total_completion_tokens']==192
    assert not p['execution_authorized']
    m.validate_plan(m.plan())


def test_pair():
    r=m.verify_pair(pair())
    assert r['distinct_receipts']==2 and r['matched_pairs']==6
    assert r['synthetic_fixture'] and r['order_contract_verified']
    assert not r['execution_order_independently_authenticated'] and not r['promotion_authorized']


def test_order_mismatch():
    with pytest.raises(ValueError,match='order_mismatch'):
        m.block_witness(f.synthetic(0),1,[list(x) for x in m.ORDERS[0]],synthetic=True)


def test_duplicate_receipt():
    raw=f.synthetic(0)
    blocks=[m.block_witness(raw,i,[list(x) for x in order],synthetic=True) for i,order in enumerate(m.ORDERS)]
    with pytest.raises(ValueError,match='duplicate_block_receipt'):
        m.verify_pair(blocks)


def test_mixed_provenance():
    blocks=pair()
    blocks[1]=m.block_witness(f.synthetic(1),1,[list(x) for x in m.ORDERS[1]],synthetic=False)
    with pytest.raises(ValueError,match='mixed_provenance'):
        m.verify_pair(blocks)


def test_tamper():
    blocks=pair()
    blocks[0]['block_witness']['source_authenticated']=True
    blocks[0]['block_sha256']=m.q.digest(blocks[0]['block_witness'])
    with pytest.raises(ValueError,match='block_integrity'):
        m.verify_pair(blocks)


def test_plan_tamper():
    p=m.plan()
    p['plan']['execution_authorized']=True
    p['plan_sha256']=m.q.digest(p['plan'])
    with pytest.raises(ValueError,match='plan_mismatch'):
        m.validate_plan(p)
