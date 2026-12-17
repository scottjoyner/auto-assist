#!/usr/bin/env python3
"""Bounded lexical retrieval comparison; synthetic labels, no semantic claims."""
from __future__ import annotations

from collections import Counter
import gzip
import hashlib
import json
import math
import re
import time

MAX_TEXT_BYTES = 8192
MAX_CANDIDATES = 128
DIM = 256
# Authored descriptions and relevance labels, not measurements or model outputs.
DOCS = {
    'prompt': 'The LFM runtime generates uppercase literals without punctuation. Compare exact match, generation token count and response latency across prompt templates.',
    'storage': 'SensorGraft stores canonical experiment receipts in compressed batches. Shared metadata, gzip, binary digests and deduplication reduce journal storage.',
    'lookup': 'A receipt identity index maps SHA256 digests to a selected native journal. Retrieve exact evidence from one batch without decompressing unrelated journals.',
    'approval': 'An independent owner approval receipt and fresh runtime projection are required for production admission. Historical observations cannot authorize execution.',
    'capacity': 'Observe busy inference slots during concurrent requests. Check model identity, generated token budget, completion status and post-experiment health.',
    'recovery': 'Dashcam archive recovery preserves original files. Match SHA256 hashes, verify custody manifests and keep source media read only.',
    'prompt_decoy': 'Uppercase output and punctuation in a typography style guide. Exact match letters in a heading; compare template formatting and printed character count.',
    'storage_decoy': 'Compressed gzip archives of garden photos and recipes. Journal notes record shared metadata and batches of tomato seedlings.',
    'lookup_decoy': 'An identity index of library books maps titles to selected shelves. Retrieve unrelated journals about art without scanning other shelves.',
    'approval_decoy': 'The owner of a building grants approval for construction permits. Historical observations of windows cannot authorize entry.',
    'capacity_decoy': 'Observe busy parking slots during concurrent arrivals. Check vehicle identity, ticket budget and completion status at the garage.',
    'recovery_decoy': 'Recover a lost password by matching account identity and verifying recovery codes. Keep original messages in the archive.',
}
QUERIES = (
    ('prompt_literal','Compare LFM prompt templates for exact uppercase output without punctuation.','prompt'),
    ('prompt_para','Which wording makes the tiny language model answer precisely with the requested letters?','prompt'),
    ('storage_literal','Reduce SensorGraft journal storage through compressed batches and shared metadata.','storage'),
    ('storage_para','Keep experiment records smaller by storing repeated information only once.','storage'),
    ('lookup_literal','Find a SHA256 receipt in its selected batch without decompressing unrelated journals.','lookup'),
    ('lookup_para','Recover one specific historical result without opening every memory container.','lookup'),
    ('approval_literal','Independent owner approval and fresh runtime projection for production admission.','approval'),
    ('approval_para','Who must permit a model to serve real tasks, beyond previous test results?','approval'),
    ('capacity_literal','Observe busy inference slots during concurrent requests and check token budget.','capacity'),
    ('capacity_para','How many generations can the physical model server handle at once while staying healthy?','capacity'),
    ('recovery_literal','Verify dashcam archive SHA256 hashes and custody manifests while preserving original files.','recovery'),
    ('recovery_para','Recover missing driving videos without changing the source media.','recovery'),
)


def normalized(text):
    raw = text.encode('utf-8')
    if not raw or len(raw) > MAX_TEXT_BYTES:
        raise ValueError('text_bound')
    tokens = re.findall(r'[a-z0-9]+', text.casefold())
    if not tokens:
        raise ValueError('empty_tokens')
    return ' '.join(tokens).encode('ascii')


def ncd(x,y):
    def z(v):
        return len(gzip.compress(v, compresslevel=9, mtime=0))
    a,b = z(x),z(y)
    return (min(z(x+b'\n'+y),z(y+b'\n'+x))-min(a,b))/max(a,b)


def jaccard(x,y):
    a,b = set(x.split()),set(y.split())
    return len(a & b)/len(a | b)


def vector(x):
    out = Counter()
    for word in x.split():
        h = hashlib.sha256(word).digest()
        out[int.from_bytes(h[:2],'big') % DIM] += 1 if h[2]&1 else -1
    return out


def cosine(a,b):
    norm = math.sqrt(sum(v*v for v in a.values())*sum(v*v for v in b.values()))
    return sum(v*b.get(k,0) for k,v in a.items())/norm if norm else 0.0


def evaluate(docs=DOCS,queries=QUERIES):
    if not 1 <= len(docs) <= MAX_CANDIDATES or not 1 <= len(queries) <= MAX_CANDIDATES:
        raise ValueError('corpus_bound')
    corpus = {k:normalized(v) for k,v in docs.items()}
    if any(expected not in corpus for _,_,expected in queries):
        raise ValueError('unknown_label')
    prepared = [(name,normalized(text),expected) for name,text,expected in queries]
    vectors = {k:vector(x) for k,x in corpus.items()}
    outputs = {}
    for method in ('ncd','jaccard','hashed_cosine'):
        ranks = []
        start = time.monotonic_ns()
        for name,q,expected in prepared:
            qvec = vector(q) if method=='hashed_cosine' else None
            scores = {k: -ncd(q,v) if method=='ncd' else jaccard(q,v) if method=='jaccard' else cosine(qvec,vectors[k]) for k,v in corpus.items()}
            order = sorted(scores,key=lambda k:(-scores[k],k))
            rank = order.index(expected)+1
            ranks.append({'query':name,'expected':expected,'rank':rank,'top':order[0]})
        elapsed = (time.monotonic_ns()-start)/1e6
        outputs[method] = {'top1':sum(r['rank']==1 for r in ranks),'top3':sum(r['rank']<=3 for r in ranks),'mrr':sum(1/r['rank'] for r in ranks)/len(ranks),'literal_top1':sum(r['rank']==1 and r['query'].endswith('_literal') for r in ranks),'paraphrase_top1':sum(r['rank']==1 and r['query'].endswith('_para') for r in ranks),'elapsed_ms':round(elapsed,3),'ranks':ranks}
    return {'schema':'fleet.lexical_retrieval_benchmark.v1','source':'authored_synthetic_labels','documents':len(docs),'queries':len(queries),'methods':outputs,'semantic_validation':False,'promotion_authorized':False,'admission':'HOLD'}


if __name__=='__main__':
    print(json.dumps(evaluate(),sort_keys=True))
