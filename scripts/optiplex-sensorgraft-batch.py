#!/usr/bin/env python3
"""Store one normalized batch in an exclusively new SensorGraft research journal."""
from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import importlib.util
import json
from pathlib import Path
import zlib


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(filename))
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


batch = load('batch', 'optiplex-receipt-batch.py')
single = load('single', 'optiplex-sensorgraft-receipt.py')
NS = 'PromptBatches'
REP = 'BatchIdentityV1'
QUERY = 'MATCH (n:PromptBatch) WHERE n.batch_sha256 = $digest RETURN n LIMIT 2'


def pack(raws):
    raw = batch.encode(raws)
    decoded = batch.decode(raw)
    digest = json.loads(raw)['batch_sha256']
    zipped = gzip.compress(raw, compresslevel=9, mtime=0)
    return {'id': digest, 'labels': ['PromptBatch'], 'embedding': [1.0], 'properties': {'batch_sha256': digest, 'payload_sha256': single.sha(raw), 'codec': 'gzip_base64_v1', 'payload_bytes': len(raw), 'receipt_count': len(decoded), 'compressed_bytes': len(zipped), 'payload': base64.b64encode(zipped).decode('ascii'), 'admission': 'HOLD', 'source_authenticated': False}}


def unpack(node):
    if set(node) != {'id', 'labels', 'embedding', 'properties'} or node['labels'] != ['PromptBatch'] or node['embedding'] != [1.0]:
        raise ValueError('node_shape')
    p = node['properties']
    if set(p) != {'batch_sha256', 'payload_sha256', 'codec', 'payload_bytes', 'receipt_count', 'compressed_bytes', 'payload', 'admission', 'source_authenticated'} or p['admission'] != 'HOLD' or p['source_authenticated'] is not False or p['codec'] != 'gzip_base64_v1':
        raise ValueError('node_contract')
    size = p['payload_bytes']
    if type(size) is not int or not 0 < size <= batch.MAX_BATCH_BYTES or not isinstance(p['payload'], str) or len(p['payload']) > 2 * batch.MAX_BATCH_BYTES:
        raise ValueError('payload_bound')
    zipped = base64.b64decode(p['payload'], validate=True)
    if type(p['compressed_bytes']) is not int or len(zipped) != p['compressed_bytes'] or len(zipped) > batch.MAX_BATCH_BYTES:
        raise ValueError('compressed_bound')
    decoder = zlib.decompressobj(31)
    raw = decoder.decompress(zipped, batch.MAX_BATCH_BYTES + 1)
    if len(raw) != size or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail or single.sha(raw) != p['payload_sha256']:
        raise ValueError('payload_integrity')
    receipts = batch.decode(raw)
    if batch.encode(receipts) != raw or node['id'] != p['batch_sha256'] or json.loads(raw)['batch_sha256'] != node['id'] or type(p['receipt_count']) is not int or len(receipts) != p['receipt_count']:
        raise ValueError('batch_identity')
    return receipts


def persist(raws, directory, binary, binary_sha256):
    node = pack(raws)
    expected = unpack(node)
    binary = Path(binary).resolve(strict=True)
    with binary.open('rb') as f:
        if hashlib.file_digest(f, 'sha256').hexdigest() != binary_sha256:
            raise ValueError('binary_hash_mismatch')
    directory = Path(directory)
    directory.mkdir(mode=0o700, exist_ok=False)
    journal = directory / 'batch.sgj'
    with (directory / 'node.json').open('x') as f:
        json.dump(node, f, sort_keys=True)
    single.cli(binary, 'journal-init', journal, NS, REP, 1)
    single.cli(binary, 'journal-node', journal, NS, directory / 'node.json')
    original = journal.read_bytes()
    status = json.loads(single.cli(binary, 'journal-status', journal))
    if status['revision'] != 2 or status['namespaces'][NS]['nodes'] != 1:
        raise ValueError('journal_state')
    for _ in range(2):
        rows = json.loads(single.cli(binary, 'journal-query', journal, NS, QUERY, json.dumps({'digest': node['id']})))
        if len(rows) != 1 or unpack(rows[0]['node']) != expected or journal.read_bytes() != original:
            raise ValueError('journal_readback')
    result = {'schema': 'fleet.normalized_journal_witness.v1', 'batch_sha256': node['id'], 'receipt_count': len(expected), 'canonical_bytes': sum(map(len, expected)), 'batch_bytes': node['properties']['payload_bytes'], 'gzip_bytes': node['properties']['compressed_bytes'], 'journal_bytes': len(original), 'journal_sha256': single.sha(original), 'readback_verified': True, 'source_authenticated': False, 'admission': 'HOLD', 'promotion_authorized': False}
    with (directory / 'qualification.json').open('x') as f:
        json.dump(result, f, sort_keys=True)
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('new_directory', type=Path)
    p.add_argument('binary', type=Path)
    p.add_argument('binary_sha256')
    p.add_argument('receipts', nargs='+', type=Path)
    a = p.parse_args()
    if len(a.receipts) > batch.MAX_RECEIPTS:
        raise ValueError('batch_count')
    raws = []
    for path in a.receipts:
        with path.open('rb') as f:
            raws.append(f.read(batch.c.MAX_BYTES + 1))
    print(json.dumps(persist(raws, a.new_directory, a.binary, a.binary_sha256), sort_keys=True))
    return 2


if __name__ == '__main__':
    raise SystemExit(main())
