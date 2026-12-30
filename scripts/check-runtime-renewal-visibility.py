#!/usr/bin/env python3
"""Fail-closed visibility prerequisite for renewal; never grants admission.

A successful catalog check is necessary, not sufficient, for renewing a lease.
The caller must still verify physical identity, artifact and signed evidence.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
from pathlib import Path
import sys

import yaml

spec = importlib.util.spec_from_file_location('preflight', Path(__file__).with_name('fleet-runtime-admission-preflight.py'))
preflight = importlib.util.module_from_spec(spec)
spec.loader.exec_module(preflight)


def inspect_manifest(manifest, timeout=3, get_json=None):
    get_json = get_json or preflight.get_json
    if not isinstance(manifest, dict):
        raise ValueError('manifest must be a mapping')
    runtimes = manifest.get('runtimes')
    if not isinstance(runtimes, list) or not 1 <= len(runtimes) <= 32:
        raise ValueError('expected 1-32 runtimes')
    tasks = []
    seen = set()
    for r in runtimes:
        runtime_id = r['runtime_instance_id']
        if not isinstance(runtime_id, str) or not runtime_id or runtime_id in seen:
            raise ValueError('invalid or duplicate runtime identity')
        seen.add(runtime_id)
        models = r['models']
        if not isinstance(models, list) or not 1 <= len(models) <= 32:
            raise ValueError('invalid model list')
        expected = {m['provider_model'] for m in models}
        if not all(isinstance(m, str) and m.strip() for m in expected):
            raise ValueError('invalid model identity')
        paths = r['access_paths']
        if not isinstance(paths, list) or not 1 <= len(paths) <= 2:
            raise ValueError('invalid path count')
        transports = set()
        for path in paths:
            transport = path['transport']
            if transport in transports:
                raise ValueError('duplicate transport')
            transports.add(transport)
            url = preflight.private_url(path['base_url'], transport=transport)
            tasks.append((runtime_id, transport, url, expected))
        if manifest.get('require_lan_and_tailscale', True) and transports != {'lan', 'tailscale'}:
            raise ValueError('both paths required')

    def probe(task):
        runtime_id, transport, url, expected = task
        result = {'runtime_instance_id': runtime_id, 'transport': transport, 'visible': False}
        try:
            catalog = get_json(url + '/models', timeout)
            ids = {m['id'] for m in catalog['data'] if isinstance(m, dict) and isinstance(m.get('id'), str)}
            result['missing_models'] = sorted(expected - ids)
            result['visible'] = not result['missing_models']
        except Exception as exc:
            result['reason'] = type(exc).__name__
        return result

    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(probe, tasks))
    return {'visibility_prerequisite_passed': all(r['visible'] for r in results),
            'admission_applied': False, 'physical_attestation': False,
            'paths': results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('manifest', type=Path)
    parser.add_argument('--timeout', type=float, default=3)
    args = parser.parse_args()
    try:
        if not 0.2 <= args.timeout <= 5:
            raise ValueError('invalid timeout')
        if args.manifest.is_symlink() or not args.manifest.is_file():
            raise ValueError('manifest must be regular and not symlinked')
        with args.manifest.open('rb') as f:
            raw = f.read(524289)
        if len(raw) > 524288:
            raise ValueError('manifest exceeds limit')
        report = inspect_manifest(yaml.safe_load(raw), args.timeout)
    except (ValueError, TypeError, KeyError, OSError, yaml.YAMLError) as exc:
        print(json.dumps({'visibility_prerequisite_passed': False, 'admission_applied': False, 'error_type': type(exc).__name__}))
        return 2
    print(json.dumps(report, sort_keys=True))
    return 0 if report['visibility_prerequisite_passed'] else 2


if __name__ == '__main__':
    sys.exit(main())
