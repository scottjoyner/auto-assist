from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('packed', ROOT/'scripts/optiplex-packed-retrieval.py')
assert spec and spec.loader
p = importlib.util.module_from_spec(spec)
spec.loader.exec_module(p)


def test_fixture_bounds_before_native_execution():
    with pytest.raises(ValueError,match='fixture_bound'):
        p.evaluate([],[],[],ROOT/'missing')


def test_native_order_parity(tmp_path):
    rustc = os.environ.get('PROMPT_RANK_RUSTC')
    if not rustc:
        pytest.skip('explicit native compiler required')
    source = ROOT/'scripts/native/packed_retrieval.rs'
    binary = tmp_path/'packed'
    tests = tmp_path/'native-tests'
    subprocess.run([rustc,'--edition=2021','--test',str(source),'-o',str(tests)],check=True,timeout=60)
    subprocess.run([str(tests)],check=True,timeout=5)
    subprocess.run([rustc,'--edition=2021','-O',str(source),'-o',str(binary)],check=True,timeout=60)
    a = [0.0]*384
    b = [0.0]*384
    a[0] = 1.0
    b[0] = -1.0
    r = p.evaluate([a,b,a,b],['a','b'],[('a','a','a'),('b','b','b')],binary)
    assert r['native_python_order_parity'] and r['results']['1']['reranked_top1']==2
    assert r['admission']=='HOLD' and not r['promotion_authorized']


def test_cached_model_native_parity():
    model = os.environ.get('OPTIPLEX_PACKED_MODEL')
    binary = os.environ.get('OPTIPLEX_PACKED_BINARY')
    if not model or not binary:
        pytest.skip('explicit cached model and native binary required')
    r = p.evaluate(*p.quant.encoder.run(Path(model),return_vectors=True),Path(binary))
    assert r['native_python_order_parity']
    assert r['results']['3']['candidate_hits']==11
    assert r['results']['6']['candidate_hits']==12
    assert r['results']['6']['reranked_top1']==9
    assert r['results']['6']['reranked_top3']==12
