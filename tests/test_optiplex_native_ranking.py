from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('native_verifier', ROOT / 'scripts/verify-optiplex-native-ranking.py')
assert spec and spec.loader
v = importlib.util.module_from_spec(spec)
spec.loader.exec_module(v)
fixture_spec = importlib.util.spec_from_file_location('consumer_test_fixture', ROOT / 'tests/test_optiplex_prompt_evidence_consumer.py')
assert fixture_spec and fixture_spec.loader
fixture = importlib.util.module_from_spec(fixture_spec)
fixture_spec.loader.exec_module(fixture)


def test_native_parity_with_explicit_toolchain(tmp_path):
    rustc = os.environ.get('PROMPT_RANK_RUSTC')
    if not rustc:
        pytest.skip('explicit native compiler required')
    source = ROOT / 'scripts/native/prompt_rank.rs'
    binary = tmp_path / 'rank'
    test_binary = tmp_path / 'rank-tests'
    subprocess.run([rustc, '--edition=2021', '--test', str(source), '-o', str(test_binary)], check=True, timeout=60)
    subprocess.run([str(test_binary)], check=True, timeout=5)
    subprocess.run([rustc, '--edition=2021', '-O', str(source), '-o', str(binary)], check=True, timeout=60)
    result = v.verify(fixture.encode(fixture.fixture()), binary)
    assert result['native_arithmetic_parity'] is True
    assert result['admission'] == 'HOLD' and not result['promotion_authorized']


def test_mismatched_native_output_rejected(monkeypatch):
    monkeypatch.setattr(v.subprocess, 'run', lambda *args, **kwargs: subprocess.CompletedProcess([], 0, stdout='wrong\n'))
    with pytest.raises(ValueError, match='native_ranking_mismatch'):
        v.verify(fixture.encode(fixture.fixture()), ROOT / 'scripts/native/prompt_rank.rs')
