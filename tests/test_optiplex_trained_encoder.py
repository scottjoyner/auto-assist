from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location('trained_encoder', Path(__file__).resolve().parents[1]/'scripts/optiplex-trained-encoder.py')
assert spec and spec.loader
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


def test_metrics_rank_and_tie():
    result = m.metrics([[0.1,0.9],[0.5,0.5]], ['a','b'], [('q_literal','q','b'),('q_para','q','b')])
    assert result['top1']==1 and result['top3']==2
    assert result['literal_top1']==1 and result['paraphrase_top1']==0
    assert result['mrr']==0.75


def test_model_hash_rejected(tmp_path):
    (tmp_path/'model.safetensors').write_bytes(b'wrong')
    with pytest.raises(ValueError, match='model_hash_mismatch'):
        m.verify_files(tmp_path)


def test_cached_model_forward():
    path = os.environ.get('OPTIPLEX_ENCODER_MODEL')
    if not path:
        pytest.skip('explicit local model required')
    result = m.run(Path(path))
    assert result['dimension']==384 and result['metrics']['top3']==12
    assert result['metrics']['top1']==9 and not result['reference_library_parity_verified']
    assert not result['production_admission'] and not result['promotion_authorized']
