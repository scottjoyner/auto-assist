import importlib.util
from pathlib import Path
import pytest

spec = importlib.util.spec_from_file_location('visibility', Path(__file__).parents[1] / 'scripts/check-runtime-renewal-visibility.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def manifest():
    return {'runtimes': [{'runtime_instance_id': 'r1', 'models': [{'provider_model': 'native-exact'}], 'access_paths': [{'transport': 'lan', 'base_url': 'http://192.168.1.4:8100/v1'}, {'transport': 'tailscale', 'base_url': 'http://100.64.0.4:8100/v1'}]}]}


def test_visible_is_not_admission():
    result = module.inspect_manifest(manifest(), get_json=lambda *_: {'data': [{'id': 'native-exact'}]})
    assert result['visibility_prerequisite_passed'] is True
    assert result['admission_applied'] is result['physical_attestation'] is False


def test_alias_mismatch_blocks_renewal():
    result = module.inspect_manifest(manifest(), get_json=lambda *_: {'data': [{'id': 'native-exact-replaced'}]})
    assert not result['visibility_prerequisite_passed']
    assert all(x['missing_models'] == ['native-exact'] for x in result['paths'])


def test_bad_path_rejected_before_network():
    m = manifest(); m['runtimes'][0]['access_paths'][1]['base_url'] = 'http://8.8.8.8:8100/v1'
    with pytest.raises(ValueError):
        module.inspect_manifest(m, get_json=lambda *_: pytest.fail('network attempted'))


def test_failed_transport_blocks():
    def get(url, timeout):
        if '100.64.' in url: raise TimeoutError()
        return {'data': [{'id': 'native-exact'}]}
    assert not module.inspect_manifest(manifest(), get_json=get)['visibility_prerequisite_passed']


def test_multiple_runtimes_same_host_and_exact_models():
    m = manifest(); r = dict(m['runtimes'][0], runtime_instance_id='r2', models=[{'provider_model': 'other'}]); m['runtimes'].append(r)
    j = module.inspect_manifest(m, get_json=lambda *_: {'data': [{'id': 'native-exact'}, {'id': 'other'}]})
    assert j['visibility_prerequisite_passed'] and len(j['paths']) == 4
