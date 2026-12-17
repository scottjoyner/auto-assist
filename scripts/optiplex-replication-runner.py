#!/usr/bin/env python3
"""Bounded host-local runner; explicit invocation required, no admission changes."""
from __future__ import annotations

import argparse
from datetime import UTC, datetime
import importlib.util
import json
import math
import os
from pathlib import Path
import shutil

SPEC = importlib.util.spec_from_file_location('replication', Path(__file__).with_name('optiplex-counterbalanced-replication.py'))
assert SPEC and SPEC.loader
rep = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(rep)
q = rep.q
cap = q.capacity
MIN_RAM_KIB = 2 * 1024 * 1024
MIN_DISK_BYTES = 128 * 1024 * 1024


def resource_guard(directory):
    mem = {line.split(':')[0]: int(line.split()[1]) for line in Path('/proc/meminfo').read_text().splitlines() if line.startswith('MemAvailable:')}
    psi = Path('/proc/pressure/memory').read_text().splitlines()
    full = next(float(item.split('=')[1]) for line in psi if line.startswith('full ') for item in line.split() if item.startswith('avg10='))
    if mem.get('MemAvailable', 0) < MIN_RAM_KIB or not math.isfinite(full) or not 0 <= full <= 1.0 or shutil.disk_usage(directory).free < MIN_DISK_BYTES:
        raise ValueError('resource_guard')


def write_new(path, value):
    with path.open('xb') as stream:
        stream.write(q.canonical(value) + b'\n')
        stream.flush()
        os.fsync(stream.fileno())


def now():
    return datetime.now(UTC).isoformat()


def run(directory, plan_hash, *, get=cap.request, verify=cap.verify_artifact, guard=resource_guard, synthetic=False):
    if plan_hash != rep.plan()['plan_sha256']:
        raise ValueError('plan_hash_mismatch')
    if type(synthetic) is not bool:
        raise ValueError('provenance')
    # Dependency injection is for isolated tests, never a live provenance assertion.
    if not synthetic and (get is not cap.request or verify is not cap.verify_artifact or guard is not resource_guard):
        raise ValueError('live_dependency_override')
    directory = Path(directory)
    directory.mkdir(mode=0o700, exist_ok=False)
    write_new(directory / 'plan.json', rep.plan())
    write_new(directory / 'run-start.json', {'schema':'fleet.replication_run_start.v1','started_utc':now(),'synthetic_fixture':synthetic,'source_authenticated':False,'admission':'HOLD'})
    blocks = []
    seen_responses = set()
    attempts = 0
    tokens = 0
    try:
        for block, order in enumerate(rep.ORDERS):
            guard(directory)
            verify()
            cap.identity(get)
            if cap.slots(get):
                raise ValueError('runtime_busy')
            started = now()
            rows = {}
            observed_order = []
            for target, variant in order:
                guard(directory)
                cap.identity(get)
                attempts += 1
                write_new(directory / f'attempt-{attempts:02d}.json', {'block':block,'case':[target,variant],'started_utc':now(),'max_completion_tokens':q.MAX_TOKENS,'synthetic_fixture':synthetic})
                row = q.measure(get, target, variant)
                tokens += row['completion_tokens']
                write_new(directory / f'observation-{attempts:02d}.json', {'block':block,'case':[target,variant],'observation':row,'finished_utc':now(),'synthetic_fixture':synthetic})
                if tokens > 12*q.MAX_TOKENS or row['response_sha256'] in seen_responses:
                    raise ValueError('budget_or_duplicate_response')
                seen_responses.add(row['response_sha256'])
                if not row['stop_verified']:
                    raise ValueError('stop_not_verified')
                rows[target,variant] = row
                observed_order.append([target,variant])
            cap.identity(get)
            verify()
            guard(directory)
            if cap.slots(get):
                raise ValueError('runtime_busy_after')
            ordered = [rows[case] for case in q.CASES]
            evidence = {'schema':q.SCHEMA,'source':'host_local_client_observation','host':cap.HOST,'model':cap.MODEL,'runtime_build':cap.BUILD,'artifact_sha256':cap.FINGERPRINT,'started_utc':started,'finished_utc':now(),'budget_tokens_per_request':q.MAX_TOKENS,'observations':ordered,'summary':q.summarize(ordered),'admission':'HOLD','approved_parallel_slots':0,'owner_approval_verified':False,'reasoning_accuracy_verified':False}
            raw = q.canonical({'evidence':evidence,'evidence_sha256':q.digest(evidence)})
            witness = rep.block_witness(raw,block,observed_order,synthetic=synthetic)
            write_new(directory / f'block-{block}.json', witness)
            blocks.append(witness)
        result = {'status':'COMPLETE_RESEARCH_WITNESS','pair':rep.verify_pair(blocks),'attempts':attempts,'observed_completion_tokens':tokens,'synthetic_fixture':synthetic,'admission':'HOLD','promotion_authorized':False}
    except (OSError, ValueError, TypeError, KeyError, IndexError, TimeoutError, AttributeError, StopIteration) as exc:
        result = {'status':'INCOMPLETE_HOLD','error_type':type(exc).__name__,'attempts':attempts,'observed_completion_tokens':tokens,'completed_blocks':len(blocks),'synthetic_fixture':synthetic,'admission':'HOLD','promotion_authorized':False}
    write_new(directory / 'result.json', result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live',action='store_true')
    parser.add_argument('--plan-sha256')
    parser.add_argument('--new-directory',type=Path)
    args = parser.parse_args()
    if not args.live or args.plan_sha256 != rep.plan()['plan_sha256'] or args.new_directory is None:
        print(json.dumps({'status':'LIVE_NOT_REQUESTED_OR_PLAN_MISMATCH','admission':'HOLD'}))
        return 2
    print(json.dumps(run(args.new_directory,args.plan_sha256),sort_keys=True))
    return 2


if __name__=='__main__':
    raise SystemExit(main())
