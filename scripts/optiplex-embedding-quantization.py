#!/usr/bin/env python3
"""Measure bounded embedding storage/ranking tradeoffs on the same cached encoder."""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
from pathlib import Path
import struct
import time

spec = importlib.util.spec_from_file_location('encoder', Path(__file__).with_name('optiplex-trained-encoder.py'))
assert spec and spec.loader
encoder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(encoder)
DIM = 384
SIZES = {'fp32':1536,'fp16':768,'int8':388,'int4':196,'binary':48}


def encode(values, mode):
    if len(values)!=DIM or not all(math.isfinite(x) and abs(x)<=1.00001 for x in values):
        raise ValueError('embedding_bound')
    if mode in ('fp32','fp16'):
        return struct.pack('<'+('f' if mode=='fp32' else 'e')*DIM,*values)
    if mode=='binary':
        return bytes(sum((values[i+j]>=0)<<j for j in range(8)) for i in range(0,DIM,8))
    if mode not in ('int8','int4'):
        raise ValueError('codec')
    limit = 127 if mode=='int8' else 7
    scale = max(abs(x) for x in values)/limit or 1.0
    scale_bytes = struct.pack('<f',scale)
    scale = struct.unpack('<f',scale_bytes)[0]
    if not math.isfinite(scale) or scale <= 0:
        raise ValueError('scale_underflow')
    q = [max(-limit,min(limit,round(x/scale))) for x in values]
    if mode=='int8':
        return scale_bytes+struct.pack('<'+'b'*DIM,*q)
    return scale_bytes+bytes((q[i]&15)|((q[i+1]&15)<<4) for i in range(0,DIM,2))


def decode(raw, mode):
    if mode not in SIZES or len(raw)!=SIZES[mode]:
        raise ValueError('codec_size')
    if mode in ('fp32','fp16'):
        values = list(struct.unpack('<'+('f' if mode=='fp32' else 'e')*DIM,raw))
    elif mode=='binary':
        values = [1.0 if b&(1<<j) else -1.0 for b in raw for j in range(8)]
    else:
        scale = struct.unpack('<f',raw[:4])[0]
        if not math.isfinite(scale) or not 0<scale<=1.0:
            raise ValueError('scale')
        if mode=='int8':
            q = struct.unpack('<'+'b'*DIM,raw[4:])
            if -128 in q:
                raise ValueError('reserved_code')
        else:
            q = [n if n<8 else n-16 for b in raw[4:] for n in (b&15,b>>4)]
            if -8 in q:
                raise ValueError('reserved_code')
        values = [x*scale for x in q]
    norm = math.sqrt(sum(x*x for x in values))
    if not math.isfinite(norm) or not norm:
        raise ValueError('embedding_norm')
    return [x/norm for x in values]


def evaluate(vectors,ids,queries):
    docs, qs = vectors[:len(ids)], vectors[len(ids):]
    if len(qs)!=len(queries) or not docs or not qs:
        raise ValueError('fixture_shape')
    baseline = [[sum(x*y for x,y in zip(q,d,strict=True)) for d in docs] for q in qs]
    results = {}
    for mode in SIZES:
        start = time.perf_counter_ns()
        payloads = [encode(d,mode) for d in docs]
        encode_ms = (time.perf_counter_ns()-start)/1e6
        start = time.perf_counter_ns()
        recovered = [decode(p,mode) for p in payloads]
        decode_ms = (time.perf_counter_ns()-start)/1e6
        start = time.perf_counter_ns()
        scores = [[sum(x*y for x,y in zip(q,d,strict=True)) for d in recovered] for q in qs]
        rank_ms = (time.perf_counter_ns()-start)/1e6
        results[mode] = {'bytes_per_document':len(payloads[0]),'total_document_bytes':sum(map(len,payloads)),'encode_ms':round(encode_ms,3),'decode_ms':round(decode_ms,3),'score_ms':round(rank_ms,3),'max_score_error':max(abs(a-b) for r,s in zip(scores,baseline,strict=True) for a,b in zip(r,s,strict=True)),'mean_embedding_cosine':sum(sum(x*y for x,y in zip(a,b,strict=True)) for a,b in zip(docs,recovered,strict=True))/len(docs),'metrics':encoder.metrics(scores,ids,queries)}
    return {'schema':'fleet.embedding_quantization.v1','model_sha256':encoder.PIN['model.safetensors'],'dimension':DIM,'documents':len(docs),'queries':len(qs),'query_precision':'fp32','source':'authored_synthetic_labels','reference_library_parity_verified':False,'production_admission':False,'results':results}


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('model_directory',type=Path)
    print(json.dumps(evaluate(*encoder.run(p.parse_args().model_directory,return_vectors=True)),sort_keys=True))
