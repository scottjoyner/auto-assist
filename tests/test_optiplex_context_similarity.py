from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location('sim', Path(__file__).resolve().parents[1]/'scripts/optiplex-context-similarity.py')
assert spec and spec.loader
s = importlib.util.module_from_spec(spec)
spec.loader.exec_module(s)


def test_symmetry_and_identity_order():
    a = s.normalized('runtime prompt exact output token budget '*10)
    b = s.normalized('gardening soil watering vegetables '*10)
    assert s.ncd(a,b)==s.ncd(b,a)
    assert s.ncd(a,a)<s.ncd(a,b)
    assert s.jaccard(a,a)==1
    assert s.cosine(s.vector(a),s.vector(a))==1


def test_reproducible_ranks_not_timing():
    a,b = s.evaluate(),s.evaluate()
    for r in (a,b):
        for m in r['methods'].values():
            m.pop('elapsed_ms')
    assert a==b
    assert a['documents']==12 and a['queries']==12
    assert not a['semantic_validation'] and not a['promotion_authorized']
    assert a['admission']=='HOLD'
    for m in a['methods'].values():
        assert 0<=m['top1']<=m['top3']<=12
        assert m['top1']==m['literal_top1']+m['paraphrase_top1']


@pytest.mark.parametrize('text',['','!!!','x'*8193])
def test_bounds(text):
    with pytest.raises(ValueError):
        s.normalized(text)


def test_unknown_label():
    with pytest.raises(ValueError,match='unknown_label'):
        s.evaluate({'a':'hello'},[('q','hello','b')])


def test_candidate_bound():
    with pytest.raises(ValueError,match='corpus_bound'):
        s.evaluate({str(i):'x' for i in range(129)},s.QUERIES)
