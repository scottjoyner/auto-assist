from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('strategy',ROOT/'scripts/optiplex-outcome-strategy.py')
assert spec and spec.loader
s = importlib.util.module_from_spec(spec)
spec.loader.exec_module(s)
spec = importlib.util.spec_from_file_location('fixture',ROOT/'tests/test_optiplex_receipt_batch.py')
assert spec and spec.loader
f = importlib.util.module_from_spec(spec)
spec.loader.exec_module(f)


def test_paired_counts_and_replay():
    raw = f.synthetic(0)
    d = s.evaluate([raw,raw])['witness']
    assert d['input_receipts']==2 and d['distinct_receipts']==1
    assert d['matched_pairs']==sum(d['paired_counts'].values())==3
    assert len(d['paired_observations'])==3
    assert not d['execution_authorized'] and not d['promotion_authorized']
    assert not d['sample_floor_met'] and d['admission']=='HOLD'
    plan = d['next_experiment']
    assert plan['max_requests']==6 and plan['max_total_completion_tokens']==96
    assert plan['concurrency']==1 and plan['status']=='PROPOSED_NOT_EXECUTED'
    assert plan['requires_explicit_execution_authorization']


def test_deterministic_order():
    a,b = f.synthetic(0),f.synthetic(1)
    assert s.evaluate([a,b])==s.evaluate([b,a])


def test_uncertainty():
    assert s.sign_test(1,0)==1.0
    assert s.sign_test(0,0)==1.0
    assert s.sign_test(5,0)==0.0625
    lo,hi = s.wilson(3,3)
    assert 0.43<lo<0.45 and hi==1.0
    assert s.wilson(2,3)[0]<lo


def test_no_promotion_at_floor():
    d = s.evaluate([f.synthetic(i) for i in range(10)])['witness']
    assert d['sample_floor_met'] and d['distinct_receipts']==10
    assert not d['statistical_superiority_established'] and not d['promotion_authorized']


def test_repeated_responses_rejected():
    raw = f.synthetic(0)
    e = s.c.parse(raw)['evidence']
    e['finished_utc']='2026-12-17T00:00:02+00:00'
    with pytest.raises(ValueError,match='duplicate_response_observation'):
        s.evaluate([raw,f.f.encode(e)])


@pytest.mark.parametrize('n',[0,33])
def test_bound(n):
    with pytest.raises(ValueError,match='receipt_count'):
        s.evaluate([f.synthetic(0)]*n)
