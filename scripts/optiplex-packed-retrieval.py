#!/usr/bin/env python3
"""Compare packed native candidate retrieval and INT4 reranking against Python."""
from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path
import struct
import subprocess

spec = importlib.util.spec_from_file_location('quant', Path(__file__).with_name('optiplex-embedding-quantization.py'))
assert spec and spec.loader
quant = importlib.util.module_from_spec(spec)
spec.loader.exec_module(quant)


def evaluate(vectors, ids, queries, binary):
    docs, qs = vectors[:len(ids)], vectors[len(ids):]
    if not 1 <= len(docs) <= 128 or not 1 <= len(qs) <= 128 or len(qs)!=len(queries):
        raise ValueError('fixture_bound')
    signs = [quant.encode(d,'binary') for d in docs]
    ints = [quant.encode(d,'int4') for d in docs]
    decoded = [quant.decode(d,'int4') for d in ints]
    qsigns = [quant.encode(q,'binary') for q in qs]
    raw = struct.pack('<HH',len(docs),len(qs))+b''.join(s+i for s,i in zip(signs,ints,strict=True))+b''.join(s+quant.encode(q,'fp32') for s,q in zip(qsigns,qs,strict=True))
    result = subprocess.run([str(Path(binary).resolve(strict=True))],input=raw,capture_output=True,check=True,timeout=5).stdout.decode().splitlines()
    if len(result)!=5*len(qs):
        raise ValueError('native_output_shape')
    cases = {str(k):[] for k in (1,3,6,12)}
    for j,(query,s) in enumerate(zip(qs,qsigns,strict=True)):
        expected = ids.index(queries[j][2])
        distances = [sum((a^b).bit_count() for a,b in zip(s,d,strict=True)) for d in signs]
        order = sorted(range(len(ids)),key=lambda i:(distances[i],i))
        if result[j*5].split('\t')!=['candidate',*map(str,order)]:
            raise ValueError('native_hamming_mismatch')
        scores = [sum(a*b for a,b in zip(query,d,strict=True)) for d in decoded]
        for i,k in enumerate((1,3,6,12),1):
            subset = order[:k]
            rank = sorted(subset,key=lambda i:(-scores[i],i))
            if result[j*5+i].split('\t')!=['rerank',str(min(k,len(docs))),*map(str,rank)]:
                raise ValueError('native_int4_mismatch')
            cases[str(k)].append({'query':queries[j][0],'candidate_hit':expected in subset,'reranked_top1':rank[0]==expected,'reranked_top3':expected in rank[:3],'ranked_document_ids':[ids[i] for i in rank]})
    return {'schema':'fleet.packed_retrieval.v1','source':'authored_synthetic_labels','model_sha256':quant.encoder.PIN['model.safetensors'],'queries':len(qs),'documents':len(docs),'native_python_order_parity':True,'query_candidate_precision':'binary','query_rerank_precision':'fp32','bytes_per_document':244,'reference_library_parity_verified':False,'promotion_authorized':False,'admission':'HOLD','results':{k:{'candidate_hits':sum(x['candidate_hit'] for x in rows),'reranked_top1':sum(x['reranked_top1'] for x in rows),'reranked_top3':sum(x['reranked_top3'] for x in rows),'cases':rows} for k,rows in cases.items()}}


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('model',type=Path)
    p.add_argument('binary',type=Path)
    a=p.parse_args()
    print(json.dumps(evaluate(*quant.encoder.run(a.model,return_vectors=True),a.binary),sort_keys=True))
