#!/usr/bin/env python3
"""Opt-in, host-local paired prompt measurements; no admission or publishing."""
from __future__ import annotations

import argparse
from datetime import UTC, datetime
import hashlib
import importlib.util
import json
from pathlib import Path
import time

SPEC = importlib.util.spec_from_file_location('optiplex_capacity', Path(__file__).with_name('optiplex-capacity-nonadmitting-canary.py'))
assert SPEC and SPEC.loader
capacity = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(capacity)

SCHEMA = 'fleet.prompt_qualification.v1'
MAX_TOKENS = 16
CASES = (('OK', 'baseline'), ('OK', 'literal'), ('YES', 'literal'), ('YES', 'baseline'), ('NO', 'baseline'), ('NO', 'literal'))


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode('utf-8')


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def prompt(target, variant):
    if (target, variant) not in CASES:
        raise ValueError('unknown_case')
    if variant == 'baseline':
        return f'Reply with the word {target}.'
    length = {2: 'two', 3: 'three'}[len(target)]
    return f'Output exactly these {length} uppercase letters: {target}. Do not add punctuation or other text.'


def measure(get, target, variant):
    if capacity.slots(get):
        raise ValueError('runtime_busy')
    payload = {'model': capacity.MODEL, 'messages': [{'role': 'user', 'content': prompt(target, variant)}], 'max_tokens': MAX_TOKENS, 'temperature': 0, 'stream': False}
    started = time.monotonic()
    d = get('/v1/chat/completions', payload)
    elapsed = round((time.monotonic() - started) * 1000)
    count = d.get('usage', {}).get('completion_tokens')
    choice = d['choices'][0]
    content = choice['message']['content']
    if d.get('model') != capacity.MODEL or type(count) is not int or not 1 <= count <= MAX_TOKENS or not isinstance(content, str) or not content.strip() or elapsed < 0:
        raise ValueError('completion_unverified')
    return {'target': target, 'variant': variant, 'request_sha256': digest(payload), 'response_sha256': digest(d), 'completion_tokens': count, 'elapsed_ms': elapsed, 'exact_trimmed': content.strip() == target, 'exact_raw': content == target, 'stop_verified': choice.get('finish_reason') == 'stop'}


def summarize(rows):
    return {variant: {'trials': len(group), 'exact_trimmed': sum(r['exact_trimmed'] for r in group), 'exact_raw': sum(r['exact_raw'] for r in group), 'completion_tokens': sum(r['completion_tokens'] for r in group), 'elapsed_ms': sum(r['elapsed_ms'] for r in group)} for variant in ('baseline', 'literal') for group in [[r for r in rows if r['variant'] == variant]]}


def run(get=capacity.request, verify=capacity.verify_artifact):
    verify()
    capacity.identity(get)
    started = datetime.now(UTC).isoformat()
    rows = [measure(get, target, variant) for target, variant in CASES]
    capacity.identity(get)
    verify()
    if capacity.slots(get):
        raise ValueError('runtime_busy_after')
    evidence = {'schema': SCHEMA, 'source': 'host_local_client_observation', 'host': capacity.HOST, 'model': capacity.MODEL, 'runtime_build': capacity.BUILD, 'artifact_sha256': capacity.FINGERPRINT, 'started_utc': started, 'finished_utc': datetime.now(UTC).isoformat(), 'budget_tokens_per_request': MAX_TOKENS, 'observations': rows, 'summary': summarize(rows), 'admission': 'HOLD', 'approved_parallel_slots': 0, 'owner_approval_verified': False, 'reasoning_accuracy_verified': False}
    return {'evidence': evidence, 'evidence_sha256': digest(evidence)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true')
    args = parser.parse_args(argv)
    result = {'status': 'HOLD', 'approved_parallel_slots': 0, 'reason': 'LIVE_NOT_REQUESTED'}
    if args.live:
        try:
            result = run()
        except (OSError, ValueError, TypeError, KeyError, IndexError, TimeoutError, AttributeError):
            result['reason'] = 'EVIDENCE_INCOMPLETE'
    print(json.dumps(result, sort_keys=True, allow_nan=False))
    return 2


if __name__ == '__main__':
    raise SystemExit(main())
