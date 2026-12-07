#!/usr/bin/env python3
"""Collect exact native llama.cpp capacity observations, never admission.

Only numeric private endpoints in the operator's explicit target file are
queried. Catalog visibility alone is not a capacity or physical proof.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import datetime
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys

spec = importlib.util.spec_from_file_location('preflight', Path(__file__).with_name('fleet-runtime-admission-preflight.py'))
preflight = importlib.util.module_from_spec(spec)
spec.loader.exec_module(preflight)


def observe_strata(result, url, model, expected_slots, expected_context, get_json, timeout):
    """Server-reported configuration/activity, not per-slot context proof."""
    def status():
        data = get_json(url + '/v1/status', timeout)
        context = data.get('context')
        concurrency = data.get('concurrency')
        if (data.get('service') != 'strata' or data.get('model') != model
                or data.get('loaded') is not True
                or type(data.get('started')) is not int or data['started'] <= 0
                or not isinstance(data.get('engine'), str) or not data['engine']
                or not isinstance(context, dict) or not isinstance(concurrency, dict)):
            raise ValueError('strata runtime identity mismatch')
        native, slots = context.get('native'), concurrency.get('serving')
        if (type(native) is not int or native != expected_context
                or type(slots) is not int or slots != expected_slots):
            raise ValueError('strata reported configuration mismatch')
        return (data['started'], data['engine'], native, slots)

    before = status()
    metrics = get_json(url + '/metrics', timeout)
    after = status()
    if before != after:
        result['reason'] = 'strata_runtime_changed'
        return result
    engine, live = metrics.get('engine'), metrics.get('live')
    if not isinstance(engine, dict) or not isinstance(live, dict):
        result['reason'] = 'strata_telemetry_missing'
        return result
    if (engine.get('engine') != before[1]
            or type(engine.get('max_context')) is not int
            or engine['max_context'] != expected_context
            or type(engine.get('batch_slots')) is not int
            or engine['batch_slots'] != expected_slots
            or type(live.get('parallel')) is not int
            or live['parallel'] != expected_slots):
        result['reason'] = 'strata_telemetry_configuration_mismatch'
        return result
    running = live.get('running')
    slots = live.get('slots')
    outside = live.get('outside_slots')
    if (type(running) is not int or running < 0
            or type(outside) is not int or not 0 <= outside <= running
            or not isinstance(slots, list) or len(slots) > expected_slots
            or any(not isinstance(s, dict) or type(s.get('slot')) is not int
                   or not 0 <= s['slot'] < expected_slots
                   or not isinstance(s.get('state'), str) or not s['state'] for s in slots)
            or len({s['slot'] for s in slots}) != len(slots)):
        result['reason'] = 'strata_slot_telemetry_invalid'
        return result
    # Strata's running count includes requests outside slots (including
    # waiting or solo-path work). The server samples requests and slots
    # separately, so a racing or incoherent observation must be retried.
    occupied = sum(s['state'] != 'idle' for s in slots)
    if len(slots) != expected_slots or running != occupied + outside:
        result['reason'] = 'strata_slot_telemetry_incoherent'
        return result
    result.update(configured_capacity_verified=True,
                  configured_parallel=expected_slots,
                  configured_context_length=expected_context,
                  reported_running_slots=occupied,
                  reported_running_requests=running,
                  reported_outside_slots=outside,
                  reported_slot_ids=sorted(s['slot'] for s in slots),
                  reported_engine=before[1],
                  reported_runtime_started=before[0],
                  context_scope='server_reported_model_context_not_per_slot',
                  reason='strata_telemetry_only_no_physical_or_full_context_proof')
    return result


def observe(targets, get_json=None, timeout=3):
    if not isinstance(targets, list) or not 1 <= len(targets) <= 16:
        raise ValueError('expected 1-16 target rows')
    get_json = get_json or preflight.get_json
    tasks = []
    seen = set()
    for row in targets:
        ident, model = row['runtime_id'], row['model_id']
        if not all(isinstance(v, str) and 0 < len(v) <= 160 for v in (ident, model)) or ident in seen:
            raise ValueError('invalid or duplicate runtime identity')
        seen.add(ident)
        url = preflight.private_url(row['base_url'], transport=row['transport']).removesuffix('/v1')
        slots, context = row['parallel_slots'], row['context_per_slot']
        if type(slots) is not int or not 1 <= slots <= 64 or type(context) is not int or not 1 <= context <= 2_000_000:
            raise ValueError('invalid expected capacity')
        backend = row.get('backend', 'llama_cpp')
        if backend not in ('llama_cpp', 'lmstudio', 'strata'):
            raise ValueError('unsupported observation backend')
        tasks.append((ident, model, url, slots, context, backend))

    def probe(task):
        ident, model, url, expected_slots, expected_context, backend = task
        result = {'runtime_id': ident, 'model_id': model, 'catalog_exact_match': False,
                  'capacity_verified': False, 'inference_admitted': False,
                  'physical_attestation': False, 'completion_verified': False}
        try:
            catalog = get_json(url + '/v1/models', timeout)
            ids = {m.get('id') for m in catalog['data'] if isinstance(m, dict) and isinstance(m.get('id'), str)}
            result['catalog_exact_match'] = model in ids
            if not result['catalog_exact_match']:
                result['reason'] = 'catalog_identity_mismatch'; return result
            if backend == 'strata':
                return observe_strata(result, url, model, expected_slots, expected_context, get_json, timeout)
            if backend == 'lmstudio':
                # Loaded-instance configuration is not a live slot/physical proof.
                native = get_json(url + '/api/v1/models', timeout)
                matches = [m for m in native['models'] if isinstance(m, dict) and m.get('key') == model]
                if len(matches) != 1:
                    result['reason'] = 'loaded_model_identity_mismatch'; return result
                instances = matches[0].get('loaded_instances')
                if not isinstance(instances, list) or len(instances) != 1 or not isinstance(instances[0], dict) or instances[0].get('id') != model:
                    result['reason'] = 'loaded_instance_identity_mismatch'; return result
                config = instances[0].get('config')
                if not isinstance(config, dict):
                    result['reason'] = 'loaded_configuration_missing'; return result
                parallel, context = config.get('parallel'), config.get('context_length')
                if type(parallel) is not int or type(context) is not int or parallel != expected_slots or context != expected_context:
                    result['reason'] = 'loaded_configuration_mismatch'; return result
                result.update(configured_capacity_verified=True, configured_parallel=parallel,
                              configured_context_length=context,
                              reason='live_slot_evidence_unavailable')
                return result
            props = get_json(url + '/props', timeout)
            if props.get('model_alias') != model or type(props.get('total_slots')) is not int or props['total_slots'] != expected_slots:
                result['reason'] = 'runtime_identity_or_capacity_mismatch'; return result
            # preflight.get_json only accepts objects; slots is a JSON array.
            slot_rows = get_slots(url + '/slots', timeout) if get_json is preflight.get_json else get_json(url + '/slots', timeout)
            if not isinstance(slot_rows, list) or len(slot_rows) != expected_slots:
                result['reason'] = 'slot_count_mismatch'; return result
            if any(not isinstance(s, dict) or type(s.get('id')) is not int or s['id'] < 0 or type(s.get('n_ctx')) is not int or s['n_ctx'] != expected_context or type(s.get('is_processing')) is not bool for s in slot_rows) or len({s['id'] for s in slot_rows}) != expected_slots:
                result['reason'] = 'slot_identity_or_context_mismatch'; return result
            result.update(capacity_verified=True, parallel_slots=expected_slots, context_per_slot=expected_context,
                          total_context_tokens=expected_slots * expected_context, idle_slots=sum(not s['is_processing'] for s in slot_rows))
        except Exception as exc:
            result['reason'] = type(exc).__name__
        return result

    with ThreadPoolExecutor(max_workers=4) as executor:
        rows = list(executor.map(probe, tasks))
    report = {'schema': 'assistx.native-runtime-slot-observation.v1',
              'observed_at_utc': datetime.datetime.now(datetime.timezone.utc).isoformat(),
              'admission_applied': False, 'observations': rows}
    report['sha256'] = hashlib.sha256(json.dumps(report, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()
    return report


def get_slots(url, timeout):
    opener = preflight.build_opener(preflight.ProxyHandler({}), preflight.NoRedirect())
    with opener.open(preflight.Request(url, headers={'Accept': 'application/json'}), timeout=timeout) as response:
        if response.status != 200:
            raise ValueError('unexpected status')
        body = response.read(preflight.MAX_BYTES + 1)
    if len(body) > preflight.MAX_BYTES:
        raise ValueError('response too large')
    return json.loads(body)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--targets', required=True, type=Path)
    parser.add_argument('--out', required=True, type=Path)
    parser.add_argument('--timeout', type=float, default=3)
    args = parser.parse_args()
    try:
        if not 0.2 <= args.timeout <= 5 or args.targets.is_symlink() or not args.targets.is_file():
            raise ValueError('invalid targets or timeout')
        with args.targets.open('rb') as f:
            raw = f.read(524289)
        if len(raw) > 524288:
            raise ValueError('targets exceed limit')
        report = observe(json.loads(raw), timeout=args.timeout)
        fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'w') as f:
            json.dump(report, f, indent=2, allow_nan=False); f.write('\n'); f.flush(); os.fsync(f.fileno())
        print(json.dumps(report, sort_keys=True))
        return 0 if all(r['capacity_verified'] for r in report['observations']) else 2
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(type(exc).__name__, file=sys.stderr); return 2


if __name__ == '__main__':
    sys.exit(main())
