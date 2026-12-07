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


def lmstudio_reply(url, _):
    if url.endswith('/api/v1/models'):
        return {'models': [{'key': 'exact', 'loaded_instances': [
            {'id': 'exact', 'config': {'parallel': 2, 'context_length': 16384}}]}]}
    if url.endswith('/v1/models'):
        return {'data': [{'id': 'exact'}]}
    pytest.fail('LM Studio configuration must not call llama.cpp slot routes')


def test_lmstudio_config_is_not_live_capacity():
    report = m.observe([target(backend='lmstudio')], lmstudio_reply)
    r = report['observations'][0]
    assert r['catalog_exact_match'] and r['configured_capacity_verified']
    assert (r['configured_parallel'], r['configured_context_length']) == (2, 16384)
    assert r['reason'] == 'live_slot_evidence_unavailable'
    assert not any(r[k] for k in ('capacity_verified', 'inference_admitted',
                                 'physical_attestation', 'completion_verified'))
    assert not report['admission_applied']
    assert 'idle_slots' not in r and 'parallel_slots' not in r


@pytest.mark.parametrize('case', ['duplicate_model', 'duplicate_instance', 'wrong_instance',
                                  'wrong_parallel', 'boolean_parallel', 'wrong_context', 'missing_config'])
def test_lmstudio_inconsistent_configuration_is_not_verified(case):
    def get(url, timeout):
        data = lmstudio_reply(url, timeout)
        if url.endswith('/api/v1/models'):
            model = data['models'][0]
            instance = model['loaded_instances'][0]
            if case == 'duplicate_model': data['models'].append(model)
            elif case == 'duplicate_instance': model['loaded_instances'].append(instance)
            elif case == 'wrong_instance': instance['id'] = 'other'
            elif case == 'wrong_parallel': instance['config']['parallel'] = 3
            elif case == 'boolean_parallel': instance['config']['parallel'] = True
            elif case == 'wrong_context': instance['config']['context_length'] = 8192
            elif case == 'missing_config': instance.pop('config')
        return data
    r = m.observe([target(backend='lmstudio')], get)['observations'][0]
    assert not r.get('configured_capacity_verified', False)
    assert not r['capacity_verified'] and not r['inference_admitted']


def test_unknown_backend_fails_before_network():
    with pytest.raises(ValueError):
        m.observe([target(backend='unknown')], lambda *_: pytest.fail('network called'))


def strata_reply(url, _):
    if url.endswith('/v1/models'):
        return {'data': [{'id': 'exact'}]}
    if url.endswith('/v1/status'):
        return {'service': 'strata', 'model': 'exact', 'loaded': True,
                'started': 12345, 'engine': 'strata-q4-lite-serve-0',
                'context': {'native': 16384}, 'concurrency': {'serving': 2}}
    if url.endswith('/metrics'):
        return {'engine': {'engine': 'strata-q4-lite-serve-0',
                           'max_context': 16384, 'batch_slots': 2},
                'live': {'parallel': 2, 'running': 1, 'outside_slots': 0,
                         'slots': [{'slot': 0, 'state': 'reading'}, {'slot': 1, 'state': 'idle'}]}}
    pytest.fail('unexpected Strata route')


def test_strata_report_is_not_physical_capacity():
    report = m.observe([target(backend='strata')], strata_reply)
    r = report['observations'][0]
    assert r['catalog_exact_match'] and r['configured_capacity_verified']
    assert r['configured_parallel'] == 2
    assert r['configured_context_length'] == 16384
    assert r['reported_running_slots'] == 1
    assert r['reported_slot_ids'] == [0, 1]
    assert r['context_scope'] == 'server_reported_model_context_not_per_slot'
    assert not any(r[k] for k in ('capacity_verified', 'inference_admitted',
                                 'physical_attestation', 'completion_verified'))
    assert 'total_context_tokens' not in r and 'idle_slots' not in r
    assert not report['admission_applied']


@pytest.mark.parametrize('fault', ['wrong_model', 'not_loaded', 'boolean_start',
    'wrong_context', 'wrong_serving', 'wrong_engine', 'wrong_batch',
    'wrong_metric_context', 'wrong_parallel', 'boolean_running',
    'excess_running', 'duplicate_slot', 'bad_slot', 'boolean_slot',
    'missing_metrics', 'restart'])
def test_strata_inconsistent_telemetry_fails_closed(fault):
    status_calls = 0

    def get(url, timeout):
        nonlocal status_calls
        d = strata_reply(url, timeout)
        if url.endswith('/v1/status'):
            status_calls += 1
            if fault == 'wrong_model': d['model'] = 'other'
            elif fault == 'not_loaded': d['loaded'] = False
            elif fault == 'boolean_start': d['started'] = True
            elif fault == 'wrong_context': d['context']['native'] = 8192
            elif fault == 'wrong_serving': d['concurrency']['serving'] = 1
            elif fault == 'restart' and status_calls == 2: d['started'] += 1
        elif url.endswith('/metrics'):
            if fault == 'wrong_engine': d['engine']['engine'] = 'different'
            elif fault == 'wrong_batch': d['engine']['batch_slots'] = 1
            elif fault == 'wrong_metric_context': d['engine']['max_context'] = 8192
            elif fault == 'wrong_parallel': d['live']['parallel'] = 1
            elif fault == 'boolean_running': d['live']['running'] = True
            elif fault == 'excess_running': d['live']['running'] = 3
            elif fault == 'duplicate_slot': d['live']['slots'][1]['slot'] = 0
            elif fault == 'bad_slot': d['live']['slots'][1]['slot'] = 2
            elif fault == 'boolean_slot': d['live']['slots'][0]['slot'] = False
            elif fault == 'missing_metrics': d.pop('engine')
        return d

    r = m.observe([target(backend='strata')], get)['observations'][0]
    assert not r.get('configured_capacity_verified', False)
    assert not r['capacity_verified'] and not r['inference_admitted']
    assert not r['physical_attestation'] and not r['completion_verified']


@pytest.mark.parametrize("running,outside,states,valid", [
    (5, 4, ["reading", "idle"], True),
    (7, 5, ["reading", "decoding"], True),
    (3, 3, ["idle", "idle"], True),
    (0, 0, ["idle", "idle"], True),
    (3, 1, ["reading", "idle"], False),
    (1, 0, ["reading", "decoding"], False),
    (1, 1, [], False),
    (1, 0, ["reading"], False),
    (1, -1, ["reading", "idle"], False),
    (1, True, ["idle", "idle"], False),
    (1, None, ["reading", "idle"], False),
])
def test_strata_distinguishes_requests_outside_slots(running, outside, states, valid):
    def get(url, timeout):
        d = strata_reply(url, timeout)
        if url.endswith("/metrics"):
            d["live"].update(running=running, outside_slots=outside,
                             slots=[{"slot": i, "state": state} for i, state in enumerate(states)])
        return d
    r = m.observe([target(backend="strata")], get)["observations"][0]
    assert r.get("configured_capacity_verified", False) is valid
    assert not r["capacity_verified"] and not r["inference_admitted"]
    assert not r["physical_attestation"] and not r["completion_verified"]
    if valid:
        assert r["reported_running_requests"] == running
        assert r["reported_outside_slots"] == outside
        assert r["reported_running_slots"] == sum(s != "idle" for s in states)
