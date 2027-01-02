from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import time

import pytest

spec = importlib.util.spec_from_file_location('optiplex_canary', Path(__file__).resolve().parents[1] / 'scripts/optiplex-capacity-nonadmitting-canary.py')
assert spec and spec.loader
c = importlib.util.module_from_spec(spec)
spec.loader.exec_module(c)


class Fake:
    def __init__(self, defect=None):
        self.defect = defect
        self.posts = []

    def __call__(self, path, payload=None):
        if path == '/props':
            return {'model_alias': c.MODEL, 'build_info': 'wrong' if self.defect == 'build' else c.BUILD, 'model_path': str(c.ARTIFACT), 'total_slots': 4}
        if path == '/v1/models':
            return {'data': [{'id': 'wrong' if self.defect == 'catalog' else c.MODEL}]}
        if path == '/slots':
            return [{'id': i, 'n_ctx': 4096, 'is_processing': self.defect == 'busy'} for i in range(4 if self.defect != 'slots' else 3)]
        assert path == '/v1/chat/completions'
        self.posts.append(payload)
        time.sleep(0.12)
        return {'model': 'wrong' if self.defect == 'model' else c.MODEL, 'usage': {'completion_tokens': 65 if self.defect == 'tokens' else 2}, 'choices': [{'message': {'content': '' if self.defect == 'empty' else 'OK'}}]}


def test_default_does_not_execute(monkeypatch, capsys):
    monkeypatch.setattr(c, 'run', lambda: pytest.fail('live execution'))
    assert c.main([]) == 2
    assert json.loads(capsys.readouterr().out)['approved_parallel_slots'] == 0


def test_success_remains_hold():
    f = Fake()
    checks = []
    result = c.run(f, lambda: checks.append(True))
    assert len(checks) == 2
    assert len(f.posts) == 3
    assert all(p['max_tokens'] == 64 and p['model'] == c.MODEL and not p['stream'] for p in f.posts)
    assert result['client_pair_completed'] is True
    assert result['server_parallel_processing_verified'] is False
    assert result['approved_parallel_slots'] == 0
    assert result['status'] == 'HOLD'


@pytest.mark.parametrize('defect', ['build', 'catalog', 'slots', 'busy'])
def test_preflight_rejects_before_generation(defect):
    f = Fake(defect)
    with pytest.raises(ValueError):
        c.run(f, lambda: None)
    assert f.posts == []


@pytest.mark.parametrize('defect', ['model', 'tokens', 'empty'])
def test_bad_completion_blocks_pair(defect):
    f = Fake(defect)
    with pytest.raises(ValueError):
        c.run(f, lambda: None)
    assert len(f.posts) == 1


def test_wrong_host_rejected(monkeypatch):
    monkeypatch.setattr(c.socket, 'gethostname', lambda: 'other')
    with pytest.raises(ValueError, match='wrong_host'):
        c.verify_artifact()


def test_unpinned_endpoint_rejected():
    with pytest.raises(ValueError, match='endpoint_not_allowed'):
        c.request('https://other.invalid')


def test_redirect_refused():
    assert c.NoRedirect().redirect_request(None, None, 302, '', {}, 'http://other.invalid') is None
