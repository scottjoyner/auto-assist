from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location('qualification', Path(__file__).resolve().parents[1] / 'scripts/optiplex-prompt-qualification.py')
assert spec and spec.loader
q = importlib.util.module_from_spec(spec)
spec.loader.exec_module(q)


class Fake:
    def __init__(self, defect=None):
        self.defect = defect
        self.posts = []
        self.props = 0

    def __call__(self, path, payload=None):
        c = q.capacity
        if path == '/props':
            self.props += 1
            return {'model_alias': c.MODEL, 'build_info': 'wrong' if self.defect == 'drift' and self.props == 2 else c.BUILD, 'model_path': str(c.ARTIFACT), 'total_slots': 4}
        if path == '/v1/models':
            return {'data': [{'id': c.MODEL}]}
        if path == '/slots':
            return [{'id': i, 'n_ctx': 4096, 'is_processing': self.defect == 'busy'} for i in range(4)]
        assert path == '/v1/chat/completions'
        target, variant = q.CASES[len(self.posts)]
        self.posts.append(payload)
        assert payload['messages'] == [{'role': 'user', 'content': q.prompt(target, variant)}]
        assert payload['max_tokens'] == 16 and not payload['stream']
        content = target + '.' if variant == 'baseline' else target
        return {'model': 'wrong' if self.defect == 'model' else c.MODEL, 'usage': {'completion_tokens': 17 if self.defect == 'budget' else 2}, 'choices': [{'finish_reason': 'stop', 'message': {'content': '' if self.defect == 'empty' else content}}]}


def test_default_no_network(monkeypatch, capsys):
    monkeypatch.setattr(q, 'run', lambda: pytest.fail('execution without opt-in'))
    assert q.main([]) == 2
    assert json.loads(capsys.readouterr().out)['reason'] == 'LIVE_NOT_REQUESTED'


def test_paired_measurements_and_digest():
    f = Fake()
    checks = []
    result = q.run(f, lambda: checks.append(True))
    e = result['evidence']
    assert len(checks) == 2 and len(f.posts) == 6
    assert result['evidence_sha256'] == q.digest(e)
    assert e['summary']['baseline']['exact_trimmed'] == 0
    assert e['summary']['literal']['exact_trimmed'] == 3
    assert e['summary']['literal']['completion_tokens'] == 6
    assert e['admission'] == 'HOLD' and e['approved_parallel_slots'] == 0
    assert e['reasoning_accuracy_verified'] is False
    assert all('content' not in row and len(row['response_sha256']) == 64 for row in e['observations'])
    e['approved_parallel_slots'] = 1
    assert q.digest(e) != result['evidence_sha256']


@pytest.mark.parametrize('defect', ['busy', 'model', 'budget', 'empty', 'drift'])
def test_fail_closed(defect):
    f = Fake(defect)
    with pytest.raises(ValueError):
        q.run(f, lambda: None)
    assert len(f.posts) == (0 if defect == 'busy' else 6 if defect == 'drift' else 1)


def test_unknown_case():
    with pytest.raises(ValueError, match='unknown_case'):
        q.prompt('UNKNOWN', 'literal')


def test_failure_does_not_emit_arbitrary_error(monkeypatch, capsys):
    def fail():
        raise ValueError('private diagnostic detail')
    monkeypatch.setattr(q, 'run', fail)
    assert q.main(['--live']) == 2
    assert 'private diagnostic detail' not in capsys.readouterr().out
