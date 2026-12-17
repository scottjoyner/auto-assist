#!/usr/bin/env python3
"""Explicit opt-in local OptiPlex capacity witness; never grants admission."""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import socket
import time
import urllib.request
from pathlib import Path

ORIGIN = 'http://127.0.0.1:1236'
MODEL = 'vulkan-iGPU'
HOST = 'scott-OptiPlex-9030-AIO'
BUILD = 'b1-925e117'
ARTIFACT = Path('/home/scott/models/LFM2.5-1.2B-Instruct-Q5_K_M.gguf')
FINGERPRINT = 'fa03f3ac4da941a53a0cd4450aacf6a80804c6a1ff885d2fdcbe9406c03215c4'
MAX_TOKENS = 64
MAX_BYTES = 65536


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request(path, payload=None):
    if (path, payload is None) not in {('/props', True), ('/slots', True), ('/v1/models', True), ('/v1/chat/completions', False)}:
        raise ValueError('endpoint_not_allowed')
    client = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    req = urllib.request.Request(ORIGIN + path, data=None if payload is None else json.dumps(payload).encode(), headers={'Content-Type': 'application/json'}, method='GET' if payload is None else 'POST')
    with client.open(req, timeout=4 if payload is None else 20) as res:
        raw = res.read(MAX_BYTES + 1)
        if res.status != 200 or len(raw) > MAX_BYTES:
            raise ValueError('response_unverified')
    return json.loads(raw)


def verify_artifact():
    if socket.gethostname() != HOST:
        raise ValueError('wrong_host')
    with ARTIFACT.open('rb') as f:
        import os
        a = os.fstat(f.fileno())
        digest = hashlib.file_digest(f, 'sha256').hexdigest()
        b = os.fstat(f.fileno())
    if digest != FINGERPRINT or (a.st_ino, a.st_size, a.st_mtime_ns) != (b.st_ino, b.st_size, b.st_mtime_ns):
        raise ValueError('artifact_mismatch')


def slots(get):
    rows = get('/slots')
    if not isinstance(rows, list) or len(rows) != 4:
        raise ValueError('slot_shape_unverified')
    if any(not isinstance(r, dict) or type(r.get('id')) is not int or type(r.get('is_processing')) is not bool or r.get('n_ctx') != 4096 for r in rows):
        raise ValueError('slot_shape_unverified')
    if {r['id'] for r in rows} != {0, 1, 2, 3}:
        raise ValueError('slot_identity_unverified')
    return sum(r['is_processing'] for r in rows)


def identity(get):
    props = get('/props')
    models = get('/v1/models')
    if props.get('model_alias') != MODEL or props.get('build_info') != BUILD or props.get('model_path') != str(ARTIFACT) or props.get('total_slots') != 4:
        raise ValueError('runtime_identity_mismatch')
    if [r.get('id') for r in models.get('data', [])] != [MODEL]:
        raise ValueError('catalog_identity_mismatch')


def completion(get):
    start = time.monotonic()
    d = get('/v1/chat/completions', {'model': MODEL, 'messages': [{'role': 'user', 'content': 'Reply with the word OK.'}], 'max_tokens': MAX_TOKENS, 'temperature': 0, 'stream': False})
    n = d.get('usage', {}).get('completion_tokens')
    content = d['choices'][0]['message']['content']
    if d.get('model') != MODEL or type(n) is not int or not 1 <= n <= MAX_TOKENS or not isinstance(content, str) or not content.strip():
        raise ValueError('completion_unverified')
    return {'tokens': n, 'elapsed_ms': round((time.monotonic() - start) * 1000), 'exact_ok': content.strip() == 'OK'}


def run(get=request, verify=verify_artifact):
    verify()
    identity(get)
    if slots(get):
        raise ValueError('runtime_busy')
    solo = completion(get)
    if slots(get):
        raise ValueError('runtime_busy')
    peak = 0
    samples = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        pair = [pool.submit(completion, get) for _ in range(2)]
        deadline = time.monotonic() + 22
        while not all(f.done() for f in pair) and time.monotonic() < deadline:
            peak = max(peak, slots(get))
            samples += 1
            time.sleep(0.1)
        results = [f.result(timeout=1) for f in pair]
    identity(get)
    verify()
    return {'status': 'HOLD', 'task_admission': 'HOLD', 'approved_parallel_slots': 0, 'model': MODEL, 'requests': [solo, *results], 'client_pair_completed': True, 'peak_observed_busy_slots': peak, 'slot_samples': samples, 'server_parallel_processing_verified': False, 'owner_signed_projection_verified': False, 'rollback_verified': False}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--live', action='store_true')
    args = p.parse_args(argv)
    result = {'status': 'HOLD', 'task_admission': 'HOLD', 'approved_parallel_slots': 0, 'reason': 'LIVE_CANARY_NOT_REQUESTED'}
    if args.live:
        try:
            result = run()
        except (OSError, ValueError, TypeError, KeyError, IndexError, TimeoutError, AttributeError):
            result['reason'] = 'CAPACITY_EVIDENCE_INCOMPLETE'
    print(json.dumps(result, sort_keys=True))
    return 2


if __name__ == '__main__':
    raise SystemExit(main())
