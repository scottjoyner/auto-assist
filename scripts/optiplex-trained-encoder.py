#!/usr/bin/env python3
"""Offline CPU MiniLM reference forward pass over the authored retrieval fixture."""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import time

SPEC = importlib.util.spec_from_file_location('lexical', Path(__file__).with_name('optiplex-context-similarity.py'))
assert SPEC and SPEC.loader
lex = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(lex)
PIN = {'model.safetensors':'53aa51172d142c89d9012cce15ae4d6cc0ca6895895114379cacb4fab128d9db', 'config.json':'953f9c0d463486b10a6871cc2fd59f223b2c70184f49815e7efbcab5d8908b41', 'tokenizer.json':'be50c3628f2bf5bb5e3a7f17b1f74611b2561a3a27eeab05e5aa30f411572037'}


def verify_files(path):
    for name, expected in PIN.items():
        with (path/name).open('rb') as f:
            if hashlib.file_digest(f,'sha256').hexdigest() != expected:
                raise ValueError('model_hash_mismatch')


def metrics(scores, ids, queries):
    ranks = []
    for row,(name,_,expected) in zip(scores,queries,strict=True):
        order = sorted(range(len(ids)),key=lambda i:(-float(row[i]),ids[i]))
        rank = [ids[i] for i in order].index(expected)+1
        ranks.append({'query':name,'expected':expected,'rank':rank,'top':ids[order[0]]})
    return {'top1':sum(r['rank']==1 for r in ranks),'top3':sum(r['rank']<=3 for r in ranks),'mrr':sum(1/r['rank'] for r in ranks)/len(ranks),'literal_top1':sum(r['rank']==1 and r['query'].endswith('_literal') for r in ranks),'paraphrase_top1':sum(r['rank']==1 and r['query'].endswith('_para') for r in ranks),'ranks':ranks}


def run(path, *, return_vectors=False, documents=None, queries=None):
    documents = lex.DOCS if documents is None else documents
    queries = lex.QUERIES if queries is None else queries
    if not 1 <= len(documents) <= 128 or not 1 <= len(queries) <= 128:
        raise ValueError("fixture_bound")
    if any(q[2] not in documents for q in queries):
        raise ValueError("unknown_label")
    if any(not isinstance(t, str) or not 1 <= len(t.encode()) <= 8192 for t in [*documents.values(), *(q[1] for q in queries)]):
        raise ValueError("text_bound")
    verify_files(path)
    import torch
    import torch.nn.functional as F
    from safetensors.torch import load_file
    from tokenizers import Tokenizer
    torch.set_num_threads(2)
    torch.set_num_interop_threads(1)
    start = time.monotonic()
    w = load_file(str(path/'model.safetensors'),device='cpu')
    tokenizer = Tokenizer.from_file(str(path/'tokenizer.json'))
    tokenizer.enable_truncation(max_length=128)
    tokenizer.enable_padding(pad_id=0,pad_token='[PAD]')
    ids = list(documents)
    texts = list(documents.values())+[q[1] for q in queries]
    enc = tokenizer.encode_batch(texts)
    tokens = torch.tensor([x.ids for x in enc])
    mask = torch.tensor([x.attention_mask for x in enc])
    types = torch.tensor([x.type_ids for x in enc])
    def dense(x,p):
        return F.linear(x,w[p+'.weight'],w[p+'.bias'])
    def norm(x,p):
        return F.layer_norm(x,(384,),w[p+'.weight'],w[p+'.bias'],1e-12)
    load_ms = (time.monotonic()-start)*1000
    start = time.monotonic()
    with torch.inference_mode():
        x = norm(w['embeddings.word_embeddings.weight'][tokens]+w['embeddings.position_embeddings.weight'][torch.arange(tokens.shape[1])]+w['embeddings.token_type_embeddings.weight'][types],'embeddings.LayerNorm')
        for i in range(6):
            p = f'encoder.layer.{i}.'
            q,k,v = [dense(x,p+'attention.self.'+n).reshape(tokens.shape[0],tokens.shape[1],12,32).transpose(1,2) for n in ('query','key','value')]
            attention = ((q@k.transpose(-1,-2))/(32**0.5)).masked_fill(mask[:,None,None,:]==0,-1e9).softmax(-1)
            a = (attention@v).transpose(1,2).contiguous().reshape_as(x)
            x = norm(x+dense(a,p+'attention.output.dense'),p+'attention.output.LayerNorm')
            x = norm(x+dense(F.gelu(dense(x,p+'intermediate.dense')),p+'output.dense'),p+'output.LayerNorm')
        vectors = F.normalize((x*mask.unsqueeze(-1)).sum(1)/mask.sum(1,keepdim=True),dim=1)
        if vectors.shape != (len(texts),384) or not torch.isfinite(vectors).all() or not torch.allclose(vectors.norm(dim=1),torch.ones(len(texts)),atol=1e-5):
            raise ValueError('embedding_integrity')
        embed_ms = (time.monotonic()-start)*1000
        start = time.monotonic()
        scores = vectors[len(ids):] @ vectors[:len(ids)].T
        result = metrics(scores.tolist(),ids,queries)
        rank_ms = (time.monotonic()-start)*1000
    verify_files(path)
    if return_vectors:
        return vectors.tolist(), ids, queries
    return {'schema':'fleet.trained_encoder_benchmark.v1','model':'all-MiniLM-L6-v2','model_sha256':PIN['model.safetensors'],'runtime':torch.__version__,'execution':'custom_reference_cpu_forward','reference_library_parity_verified':False,'dimension':384,'documents':len(ids),'queries':len(queries),'embedding_bytes_per_document':384*4,'load_and_tokenize_ms':round(load_ms,3),'embedding_ms':round(embed_ms,3),'rank_ms':round(rank_ms,3),'metrics':result,'source':'authored_synthetic_labels','production_admission':False,'promotion_authorized':False}


if __name__=='__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('model_directory',type=Path)
    print(json.dumps(run(p.parse_args().model_directory),sort_keys=True))
