#!/usr/bin/env python3
"""Create a new isolated SensorGraft receipt journal; never mutate an existing journal."""
from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import zlib

spec = importlib.util.spec_from_file_location('consumer', Path(__file__).with_name('optiplex-prompt-evidence-consumer.py'))
assert spec and spec.loader
c = importlib.util.module_from_spec(spec)
spec.loader.exec_module(c)
NS = 'PromptEvidence'
REP = 'ReceiptIdentityV1'
QUERY = 'MATCH (n:PromptQualification) WHERE n.receipt_sha256 = $digest RETURN n LIMIT 2'


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def pack(raw):
    doc = c.parse(raw)
    canonical = c.q.canonical(doc)
    rid = doc['evidence_sha256']
    compressed = gzip.compress(canonical, compresslevel=9, mtime=0)
    return {'id': rid, 'labels': ['PromptQualification'], 'properties': {'receipt_sha256': rid, 'receipt_codec': 'gzip_base64_v1', 'canonical_sha256': sha(canonical), 'canonical_bytes': len(canonical), 'compressed_bytes': len(compressed), 'compressed_receipt': base64.b64encode(compressed).decode('ascii'), 'admission': 'HOLD', 'source_authenticated': False}, 'embedding': [1.0]}


def unpack(node):
    props = node['properties']
    if props['receipt_codec'] != 'gzip_base64_v1' or props['admission'] != 'HOLD' or props['source_authenticated'] is not False:
        raise ValueError('receipt_authority_or_codec')
    size = props['canonical_bytes']
    encoded = props['compressed_receipt']
    if type(size) is not int or not 0 < size <= c.MAX_BYTES or not isinstance(encoded, str) or len(encoded) > 2*c.MAX_BYTES:
        raise ValueError('receipt_size')
    compressed = base64.b64decode(encoded, validate=True)
    if type(props['compressed_bytes']) is not int or len(compressed) != props['compressed_bytes'] or len(compressed) > c.MAX_BYTES:
        raise ValueError('compressed_size')
    decoder = zlib.decompressobj(wbits=31)
    raw = decoder.decompress(compressed, c.MAX_BYTES+1)
    if len(raw) != size or not decoder.eof or decoder.unconsumed_tail or decoder.unused_data or sha(raw) != props['canonical_sha256']:
        raise ValueError('receipt_integrity')
    doc = c.parse(raw)
    if raw != c.q.canonical(doc) or node['id'] != doc['evidence_sha256'] or props['receipt_sha256'] != node['id']:
        raise ValueError('receipt_identity')
    if set(node) != {'id', 'labels', 'properties', 'embedding'} or node['labels'] != ['PromptQualification'] or node['embedding'] != [1.0] or set(props) != set(pack(raw)['properties']):
        raise ValueError('node_shape')
    return raw


def cli(binary, *args):
    return subprocess.run([str(binary), *map(str,args)], check=True, capture_output=True, text=True, timeout=10).stdout


def persist(raw, directory, binary, binary_sha256):
    node = pack(raw)
    directory = Path(directory)
    binary = Path(binary).resolve(strict=True)
    with binary.open('rb') as f:
        if hashlib.file_digest(f,'sha256').hexdigest() != binary_sha256:
            raise ValueError('binary_hash_mismatch')
    # Exclusive new directory; no existing journal, node, or receipt overwritten.
    directory.mkdir(mode=0o700, parents=False, exist_ok=False)
    journal = directory / 'receipt.sgj'
    node_file = directory / 'node.json'
    with node_file.open('x') as f:
        json.dump(node,f,sort_keys=True)
    cli(binary,'journal-init',journal,NS,REP,1)
    cli(binary,'journal-node',journal,NS,node_file)
    original = journal.read_bytes()
    status = json.loads(cli(binary,'journal-status',journal))
    if status['revision'] != 2 or status['namespaces'][NS]['nodes'] != 1:
        raise ValueError('journal_state')
    for _ in range(2):
        rows = json.loads(cli(binary,'journal-query',journal,NS,QUERY,json.dumps({'digest':node['id']})))
        if len(rows) != 1 or unpack(rows[0]['node']) != c.q.canonical(c.parse(raw)) or journal.read_bytes() != original:
            raise ValueError('readback_mismatch')
    result = {'schema':'fleet.compressed_journal_witness.v1','receipt_sha256':node['id'],'journal_sha256':sha(original),'journal_bytes':len(original),'canonical_bytes':node['properties']['canonical_bytes'],'compressed_bytes':node['properties']['compressed_bytes'],'encoded_bytes':len(node['properties']['compressed_receipt']),'readback_verified':True,'source_authenticated':False,'admission':'HOLD','promotion_authorized':False}
    with (directory/'qualification.json').open('x') as f:
        json.dump(result,f,sort_keys=True)
    return result


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('receipt',type=Path)
    p.add_argument('new_directory',type=Path)
    p.add_argument('binary',type=Path)
    p.add_argument('binary_sha256')
    a=p.parse_args()
    with a.receipt.open('rb') as f:
        result=persist(f.read(c.MAX_BYTES+1),a.new_directory,a.binary,a.binary_sha256)
    print(json.dumps(result,sort_keys=True))
    return 2


if __name__=='__main__':
    raise SystemExit(main())
