from __future__ import annotations

import importlib.util
import math
import os
from pathlib import Path
import struct

import pytest

spec = importlib.util.spec_from_file_location('quant', Path(__file__).resolve().parents[1]/'scripts/optiplex-embedding-quantization.py')
assert spec and spec.loader
q = importlib.util.module_from_spec(spec)
spec.loader.exec_module(q)


def sample():
    v = [math.sin(i*0.12) for i in range(q.DIM)]
    norm = math.sqrt(sum(x*x for x in v))
    return [x/norm for x in v]


@pytest.mark.parametrize('mode',q.SIZES)
def test_sizes_and_normalization(mode):
    v = sample()
    raw = q.encode(v,mode)
    assert len(raw)==q.SIZES[mode]
    assert raw==q.encode(v,mode)
    restored = q.decode(raw,mode)
    assert len(restored)==q.DIM
    assert math.isclose(sum(x*x for x in restored),1.0,abs_tol=1e-6)
    assert sum(a*b for a,b in zip(v,restored,strict=True))>0.7
    with pytest.raises(ValueError,match='codec_size'):
        q.decode(raw[:-1],mode)


@pytest.mark.parametrize('values',[[0.0], [float('nan')]*384, [2.0]*384])
def test_invalid_input(values):
    with pytest.raises(ValueError,match='embedding_bound'):
        q.encode(values,'int4')


def test_reserved_codes():
    with pytest.raises(ValueError,match='reserved_code'):
        q.decode(struct.pack('<f',0.1)+bytes([128])*384,'int8')
    with pytest.raises(ValueError,match='reserved_code'):
        q.decode(struct.pack('<f',0.1)+bytes([136])*192,'int4')


@pytest.mark.parametrize('scale',[0.0,float('nan'),float('inf'),-1.0])
def test_invalid_scale(scale):
    with pytest.raises(ValueError,match='scale'):
        q.decode(struct.pack('<f',scale)+bytes([1])*384,'int8')


def test_scale_underflow():
    with pytest.raises(ValueError,match='scale_underflow'):
        q.encode([1e-100]*384,'int4')


def test_zero_norm():
    with pytest.raises(ValueError,match='embedding_norm'):
        q.decode(bytes(1536),'fp32')


def test_unknown_codec():
    with pytest.raises(ValueError,match='codec'):
        q.encode(sample(),'bad')


def test_cached_model_quantization():
    path = os.environ.get('OPTIPLEX_QUANT_MODEL')
    if not path:
        pytest.skip('explicit local model required')
    result = q.evaluate(*q.encoder.run(Path(path),return_vectors=True))
    assert result['query_precision']=='fp32' and not result['production_admission']
    for mode,r in result['results'].items():
        assert r['bytes_per_document']==q.SIZES[mode]
        assert r['metrics']['top1']==9 and r['metrics']['top3']==12
