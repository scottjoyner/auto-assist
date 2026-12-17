#!/usr/bin/env python3
"""Compare a standalone Rust witness to the validated Python receipt ranking."""
from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path
import sqlite3
import subprocess

spec = importlib.util.spec_from_file_location('consumer', Path(__file__).with_name('optiplex-prompt-evidence-consumer.py'))
assert spec and spec.loader
consumer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(consumer)


def verify(raw, binary):
    doc = consumer.parse(raw)
    rows = doc['evidence']['observations']
    data = ''.join('\t'.join(map(str, [r['target'], r['variant'], int(r['exact_raw']), int(r['stop_verified']), r['completion_tokens'], r['elapsed_ms']])) + '\n' for r in rows)
    with sqlite3.connect(':memory:') as db:
        consumer.init(db)
        consumer.ingest(db, raw)
        expected = consumer.rank(db)
    lines = []
    for name in ('baseline', 'literal'):
        stats = expected['profiles'][name]
        lines.append('\t'.join(map(str, [name, stats['trials'], stats['exact_raw'], stats['completion_tokens'], stats['elapsed_ms']])))
    lines += ['observed_winner\t' + expected['observed_order'][0], 'promotion_authorized\tfalse', 'admission\tHOLD']
    output = subprocess.run([str(Path(binary).resolve(strict=True))], input=data, text=True, capture_output=True, timeout=5, check=True).stdout
    if output != '\n'.join(lines) + '\n':
        raise ValueError('native_ranking_mismatch')
    evidence = {'receipt_sha256': doc['evidence_sha256'], 'ranking_sha256': consumer.q.digest(expected), 'native_arithmetic_parity': True, 'source_authentication_verified': False, 'promotion_authorized': False, 'admission': 'HOLD'}
    return evidence


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('receipt', type=Path)
    p.add_argument('binary', type=Path)
    args = p.parse_args()
    with args.receipt.open('rb') as f:
        evidence = verify(f.read(consumer.MAX_BYTES + 1), args.binary)
    print(json.dumps(evidence, sort_keys=True))
    return 2


if __name__ == '__main__':
    raise SystemExit(main())
