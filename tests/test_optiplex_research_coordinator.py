from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest

ROOT=Path(__file__).resolve().parents[1]
SPEC=importlib.util.spec_from_file_location('coordinator',ROOT/'scripts/optiplex-research-coordinator.py')
assert SPEC and SPEC.loader
m=importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(m)


def test_unpinned_history_rejected():
    with pytest.raises(ValueError,match='historical_receipt_pin'):
        m.historical(b'{}')


def test_handoff_is_bounded_and_nonexecuting():
    p=m.handoff()
    assert p['max_requests']==12 and p['max_completion_tokens']==192
    assert p['admission']=='HOLD' and not p['execution_authorized'] and not p['promotion_authorized']
    assert p==m.handoff()
    m.rep.validate_plan(p['plan'])


def test_input_bound(tmp_path):
    p=tmp_path/'oversize'
    p.write_bytes(b'x'*11)
    with pytest.raises(ValueError,match='input_bound'):
        m.bounded_read(p,10)


def test_historical_end_to_end():
    paths=[os.environ.get('OPTIPLEX_COORD_'+name) for name in ('RECEIPT','MODEL','PACKED','INDEX','JOURNAL_ROOT','SG')]
    if not all(paths):
        pytest.skip('explicit historical artifacts required')
    r=m.coordinate(*paths)['coordinator']
    assert r['retrieval']['canonical_readback_verified'] and r['retrieval']['top1']==7 and r['retrieval']['top3']==8
    assert r['strategy']['witness']['distinct_receipts']==1
    assert r['new_live_requests']==0 and r['new_eligible_receipts']==0
    assert r['admission']=='HOLD' and not r['native_magnitude_integration_verified']
