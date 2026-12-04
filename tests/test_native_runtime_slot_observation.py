import importlib.util
from pathlib import Path
import pytest

spec = importlib.util.spec_from_file_location('observer', Path(__file__).parents[1] / 'scripts/observe-native-runtime-slots.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


def target(**kwargs):
    return dict(runtime_id='native-a', model_id='exact', base_url='http://172.17.0.1:8100', transport='lan', parallel_slots=2, context_per_slot=16384, **kwargs)


def reply(url, _):
    if url.endswith('/models'): return {'data': [{'id': 'exact'}]}
    if url.endswith('/props'): return {'model_alias': 'exact', 'total_slots': 2}
    return [{'id': 0, 'n_ctx': 16384, 'is_processing': False}, {'id': 1, 'n_ctx': 16384, 'is_processing': True}]


def test_exact_context_and_idle_count_not_admission():
    r = m.observe([target()], reply)['observations'][0]
    assert r['capacity_verified'] and r['idle_slots'] == 1 and r['total_context_tokens'] == 32768
    assert not r['inference_admitted'] and not r['physical_attestation'] and not r['completion_verified']


@pytest.mark.parametrize('route,value', [('/models', {'data': [{'id': 'other'}]}), ('/props', {'model_alias': 'other', 'total_slots': 2}), ('/slots', [{'id': 0, 'n_ctx': 32768, 'is_processing': False}]), ('/slots', [{'id': 0, 'n_ctx': 16384, 'is_processing': False}] * 2)])
def test_inconsistent_evidence_blocks(route, value):
    r = m.observe([target()], lambda url, t: value if url.endswith(route) else reply(url,t))['observations'][0]
    assert not r['capacity_verified']


def test_unsafe_address_rejected_before_request():
    t = target(); t['base_url'] = 'http://8.8.8.8:8100'
    with pytest.raises(ValueError): m.observe([t], lambda *_: pytest.fail('network called'))


def test_duplicate_runtime_rejected_before_request():
    with pytest.raises(ValueError): m.observe([target(), target()], lambda *_: pytest.fail('network called'))
