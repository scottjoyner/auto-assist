#!/usr/bin/env python3
"""Compact, versioned digest index for immutable SensorGraft batch journals."""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
import struct

spec = importlib.util.spec_from_file_location('receipt_index', Path(__file__).with_name('optiplex-receipt-index.py'))
assert spec and spec.loader
idx = importlib.util.module_from_spec(spec)
spec.loader.exec_module(idx)
MAGIC = b'OPIX\x01'
HEADER = struct.Struct('>BH')
ROW = struct.Struct('>32sB')
MAX_RECORDS = idx.MAX_BATCHES * idx.adapter.batch.MAX_RECEIPTS
MAX_BYTES = len(MAGIC) + HEADER.size + idx.MAX_BATCHES * (1 + 80 + 65) + MAX_RECORDS * ROW.size


def validate(doc):
    if not isinstance(doc, dict) or set(doc) != {'schema', 'batches', 'receipts', 'admission'} or doc['schema'] != idx.SCHEMA or doc['admission'] != 'HOLD':
        raise ValueError('index_contract')
    batches, receipts = doc['batches'], doc['receipts']
    if not isinstance(batches, dict) or not isinstance(receipts, dict) or not 1 <= len(batches) <= idx.MAX_BATCHES or not 1 <= len(receipts) <= MAX_RECORDS:
        raise ValueError('index_bound')
    counts = dict.fromkeys(batches, 0)
    for name, entry in batches.items():
        if not idx.NAME.fullmatch(name) or not isinstance(entry, dict) or set(entry) != {'batch_sha256', 'journal_sha256', 'receipt_count'} or not all(idx.digest_ok(entry[k]) for k in ('batch_sha256','journal_sha256')) or type(entry['receipt_count']) is not int or not 1 <= entry['receipt_count'] <= idx.adapter.batch.MAX_RECEIPTS:
            raise ValueError('batch_contract')
    for rid, name in receipts.items():
        if not idx.digest_ok(rid) or not isinstance(name, str) or name not in counts:
            raise ValueError('receipt_contract')
        counts[name] += 1
    if any(counts[n] != batches[n]['receipt_count'] for n in batches):
        raise ValueError('count_mismatch')


def encode(doc):
    validate(doc)
    names = sorted(doc['batches'])
    ids = {name: i for i, name in enumerate(names)}
    out = bytearray(MAGIC + HEADER.pack(len(names), len(doc['receipts'])))
    for name in names:
        entry = doc['batches'][name]
        n = name.encode('ascii')
        out.extend(bytes([len(n)]) + n + bytes.fromhex(entry['batch_sha256']) + bytes.fromhex(entry['journal_sha256']) + bytes([entry['receipt_count']]))
    for rid, name in sorted(doc['receipts'].items()):
        out.extend(ROW.pack(bytes.fromhex(rid), ids[name]))
    return bytes(out)


def decode(raw):
    if not isinstance(raw, bytes) or not len(MAGIC) + HEADER.size <= len(raw) <= MAX_BYTES or not raw.startswith(MAGIC):
        raise ValueError('binary_header')
    pos = len(MAGIC)
    n, r = HEADER.unpack_from(raw, pos)
    pos += HEADER.size
    if not 1 <= n <= idx.MAX_BATCHES or not 1 <= r <= MAX_RECORDS:
        raise ValueError('binary_count')
    batches, names = {}, []
    for _ in range(n):
        if pos >= len(raw):
            raise ValueError('truncated_name')
        size = raw[pos]
        pos += 1
        if not 1 <= size <= 80 or pos + size + 65 > len(raw):
            raise ValueError('truncated_batch')
        name = raw[pos:pos+size].decode('ascii')
        pos += size
        if name in batches:
            raise ValueError('duplicate_batch')
        batches[name] = {'batch_sha256': raw[pos:pos+32].hex(), 'journal_sha256': raw[pos+32:pos+64].hex(), 'receipt_count': raw[pos+64]}
        names.append(name)
        pos += 65
    if len(raw) != pos + r * ROW.size:
        raise ValueError('binary_length')
    receipts = {}
    for digest, batch_id in ROW.iter_unpack(raw[pos:]):
        rid = digest.hex()
        if batch_id >= n or rid in receipts:
            raise ValueError('binary_row')
        receipts[rid] = names[batch_id]
    doc = {'schema': idx.SCHEMA, 'batches': batches, 'receipts': receipts, 'admission': 'HOLD'}
    if encode(doc) != raw:
        raise ValueError('noncanonical_binary')
    return doc


def lookup(raw, expected_hash, root, rid, binary, binary_hash):
    if len(raw) > MAX_BYTES or hashlib.sha256(raw).hexdigest() != expected_hash:
        raise ValueError('binary_hash_mismatch')
    doc = decode(raw)
    canonical = idx.c.q.canonical(doc)
    return idx.lookup(canonical, hashlib.sha256(canonical).hexdigest(), root, rid, binary, binary_hash)
