#!/usr/bin/env python3
"""Research-only binding of native semantic fixture candidates to indexed receipts."""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(filename))
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


packed = load('packed', 'optiplex-packed-retrieval.py')
index = load('binary_index', 'optiplex-binary-index.py')
lex = packed.quant.encoder.lex
c = index.idx.c
LIVE = 'ea74b1c436535e7ea4f461e851edaad4f9be8b6fe86eb57b7862b3cb56759076'


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def build_bindings(index_bytes):
    doc = index.decode(index_bytes)
    receipts = doc['receipts']
    synthetic = sorted(r for r,n in receipts.items() if n=='synthetic32')
    if receipts.get(LIVE)!='actual' or len(synthetic)<len(lex.DOCS)-1:
        raise ValueError('fixture_index')
    rows = {}
    it = iter(synthetic)
    for key,text in lex.DOCS.items():
        rows[key] = {'context_sha256':sha(text.encode()),'receipt_sha256':LIVE if key=='prompt' else next(it),'provenance':'live_observation' if key=='prompt' else 'synthetic_fixture_binding'}
    return c.q.canonical({'schema':'fleet.semantic_fixture_bindings.v1','index_sha256':sha(index_bytes),'model_sha256':packed.quant.encoder.PIN['model.safetensors'],'documents':rows,'admission':'HOLD'})


def verify_bindings(raw, expected_hash, index_bytes, index_hash):
    if len(raw)>16384 or sha(raw)!=expected_hash or sha(index_bytes)!=index_hash:
        raise ValueError('binding_or_index_hash')
    if raw!=build_bindings(index_bytes):
        raise ValueError('binding_contract')
    return json.loads(raw)['documents']


def select(order, bindings, *, allow_synthetic=False):
    if not order or len(set(order))!=len(order) or any(k not in bindings for k in order):
        raise ValueError('candidate_contract')
    key=order[0]
    row=bindings[key]
    if row['provenance']!='live_observation' and not allow_synthetic:
        return None
    return {'document_id':key,**row}


def retrieve(order, bindings, index_bytes, index_hash, root, binary, binary_hash, *, allow_synthetic=False):
    chosen=select(order,bindings,allow_synthetic=allow_synthetic)
    if chosen is None:
        return {'status':'SYNTHETIC_TOP_CANDIDATE_BLOCKED','admission':'HOLD','batches_decoded':0}
    raw, report=index.lookup(index_bytes,index_hash,root,chosen['receipt_sha256'],binary,binary_hash)
    doc=c.parse(raw)
    if doc['evidence_sha256']!=chosen['receipt_sha256']:
        raise ValueError('receipt_binding_mismatch')
    return {'status':'RESEARCH_READBACK_VERIFIED',**chosen,'canonical_sha256':sha(raw),'canonical_bytes':len(raw),'batches_decoded':report['batches_decoded'],'admission':'HOLD','source_authenticated':False,'promotion_authorized':False}


def evaluate(vectors, ids, queries, packed_binary, packed_hash, bindings_raw, bindings_hash, index_bytes, index_hash, root, sg_binary, sg_hash):
    bindings=verify_bindings(bindings_raw,bindings_hash,index_bytes,index_hash)
    if list(ids)!=list(lex.DOCS) or tuple(queries)!=lex.QUERIES:
        raise ValueError('fixture_identity')
    packed_binary=index.idx.checked_binary(packed_binary,packed_hash)
    ranking=packed.evaluate(vectors,ids,queries,packed_binary)
    rows=[]
    for case in ranking['results']['6']['cases']:
        order=case['ranked_document_ids']
        live=retrieve(order,bindings,index_bytes,index_hash,root,sg_binary,sg_hash)
        research=live if live['status']=='RESEARCH_READBACK_VERIFIED' else retrieve(order,bindings,index_bytes,index_hash,root,sg_binary,sg_hash,allow_synthetic=True)
        rows.append({'query':case['query'],'live_only':live,'research':research})
    return {'schema':'fleet.semantic_evidence_fixture.v1','queries':len(rows),'native_python_order_parity':ranking['native_python_order_parity'],'live_only_retrievals':sum(r['live_only']['status']=='RESEARCH_READBACK_VERIFIED' for r in rows),'synthetic_blocked':sum(r['live_only']['status']=='SYNTHETIC_TOP_CANDIDATE_BLOCKED' for r in rows),'research_readbacks':sum(r['research']['status']=='RESEARCH_READBACK_VERIFIED' for r in rows),'bindings_sha256':bindings_hash,'index_sha256':index_hash,'fixture_bindings_not_semantic_provenance':True,'admission':'HOLD','promotion_authorized':False,'rows':rows}
