#!/usr/bin/env python3
"""Bounded digest-indexed lookup across immutable research batch journals."""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import re

spec = importlib.util.spec_from_file_location('native_batch', Path(__file__).with_name('optiplex-sensorgraft-batch.py'))
assert spec and spec.loader
adapter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(adapter)
c = adapter.batch.c
SCHEMA = 'fleet.receipt_index.v1'
MAX_BATCHES = 32
MAX_INDEX_BYTES = 262144
MAX_JOURNAL_BYTES = 2 * 1024 * 1024
NAME = re.compile(r'[a-zA-Z0-9_-]{1,80}')


def bounded(path, size):
    if path.is_symlink() or not path.is_file():
        raise ValueError('regular_file_required')
    with path.open('rb') as f:
        raw = f.read(size + 1)
    if len(raw) > size:
        raise ValueError('file_bound')
    return raw


def digest_ok(value):
    return isinstance(value, str) and c.HEX.fullmatch(value) is not None


def child(root, name):
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise ValueError('directory_name')
    path = root / name
    if path.is_symlink() or not path.is_dir() or path.resolve().parent != root:
        raise ValueError('directory_boundary')
    return path


def checked_binary(binary, expected):
    binary = Path(binary).resolve(strict=True)
    with binary.open('rb') as f:
        if hashlib.file_digest(f, 'sha256').hexdigest() != expected:
            raise ValueError('binary_hash_mismatch')
    return binary


def read_batch(root, name, entry, binary):
    path = child(root, name) / 'batch.sgj'
    before = bounded(path, MAX_JOURNAL_BYTES)
    if adapter.single.sha(before) != entry['journal_sha256']:
        raise ValueError('journal_hash_mismatch')
    rows = json.loads(adapter.single.cli(binary, 'journal-query', path, adapter.NS, adapter.QUERY, json.dumps({'digest': entry['batch_sha256']})))
    if len(rows) != 1 or rows[0]['node']['id'] != entry['batch_sha256']:
        raise ValueError('batch_lookup')
    receipts = adapter.unpack(rows[0]['node'])
    if bounded(path, MAX_JOURNAL_BYTES) != before or len(receipts) != entry['receipt_count']:
        raise ValueError('journal_changed_or_count')
    return receipts, len(before)


def build(root, names, binary, binary_hash):
    root = Path(root).resolve(strict=True)
    binary = checked_binary(binary, binary_hash)
    if not 1 <= len(names) <= MAX_BATCHES or len(set(names)) != len(names):
        raise ValueError('batch_count')
    batches, index, response_ids = {}, {}, set()
    for name in sorted(names):
        info = json.loads(bounded(child(root, name) / 'qualification.json', 16384), object_pairs_hook=c.unique_pairs)
        entry = {k: info[k] for k in ('batch_sha256', 'journal_sha256', 'receipt_count')}
        if not all(digest_ok(entry[k]) for k in ('batch_sha256', 'journal_sha256')) or type(entry['receipt_count']) is not int or not 1 <= entry['receipt_count'] <= adapter.batch.MAX_RECEIPTS:
            raise ValueError('batch_identity')
        raws, _ = read_batch(root, name, entry, binary)
        for raw in raws:
            doc = c.parse(raw)
            rid = doc['evidence_sha256']
            if rid in index:
                raise ValueError('overlapping_receipt')
            for row in doc['evidence']['observations']:
                response = row['response_sha256']
                if response in response_ids:
                    raise ValueError('overlapping_response')
                response_ids.add(response)
            index[rid] = name
        batches[name] = entry
    return c.q.canonical({'schema': SCHEMA, 'batches': batches, 'receipts': index, 'admission': 'HOLD'})


def lookup(raw, expected_index_hash, root, rid, binary, binary_hash):
    if len(raw) > MAX_INDEX_BYTES or adapter.single.sha(raw) != expected_index_hash:
        raise ValueError('index_hash_mismatch')
    doc = json.loads(raw, object_pairs_hook=c.unique_pairs, parse_constant=c.reject_constant)
    if set(doc) != {'schema', 'batches', 'receipts', 'admission'} or doc['schema'] != SCHEMA or doc['admission'] != 'HOLD' or not digest_ok(rid):
        raise ValueError('index_contract')
    batches, index = doc['batches'], doc['receipts']
    if not isinstance(batches, dict) or not isinstance(index, dict) or not 1 <= len(batches) <= MAX_BATCHES or len(index) > MAX_BATCHES * adapter.batch.MAX_RECEIPTS:
        raise ValueError('index_bound')
    if rid not in index:
        raise ValueError('receipt_not_found')
    name = index[rid]
    root = Path(root).resolve(strict=True)
    binary = checked_binary(binary, binary_hash)
    raws, size = read_batch(root, name, batches[name], binary)
    matches = [r for r in raws if c.parse(r)['evidence_sha256'] == rid]
    if len(matches) != 1:
        raise ValueError('indexed_receipt_missing')
    return matches[0], {'receipt_sha256': rid, 'indexed_receipts': len(index), 'indexed_batches': len(batches), 'batches_decoded': 1, 'selected_journal_bytes': size, 'selected_batch_receipts': len(raws), 'admission': 'HOLD', 'source_authenticated': False}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('root', type=Path)
    p.add_argument('binary', type=Path)
    p.add_argument('binary_sha256')
    sub = p.add_subparsers(dest='action', required=True)
    b = sub.add_parser('build')
    b.add_argument('output', type=Path)
    b.add_argument('names', nargs='+')
    q = sub.add_parser('lookup')
    q.add_argument('index', type=Path)
    q.add_argument('index_sha256')
    q.add_argument('receipt_sha256')
    a = p.parse_args()
    if a.action == 'build':
        raw = build(a.root, a.names, a.binary, a.binary_sha256)
        with a.output.open('xb') as f:
            f.write(raw)
        print(json.dumps({'index_bytes': len(raw), 'index_sha256': adapter.single.sha(raw), 'admission': 'HOLD'}))
    else:
        raw, result = lookup(bounded(a.index, MAX_INDEX_BYTES), a.index_sha256, a.root, a.receipt_sha256, a.binary, a.binary_sha256)
        print(json.dumps({'receipt': json.loads(raw), 'lookup': result}, sort_keys=True))
    return 2


if __name__ == '__main__':
    raise SystemExit(main())
