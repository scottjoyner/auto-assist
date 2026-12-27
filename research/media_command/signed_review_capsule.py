"""Portable bounded signed fixture submissions. No key material or clearance."""
import json

from narration_binding import canonical, digest, match, bounded
from review_gate_evidence import Attestation, MAX_EVIDENCE
from rights_inventory import Inventory, MAX_ASSETS, MAX_DOCUMENT

MAX_CAPSULE = 160 * 1024


def encode_capsule(inventory, signature, documents, submissions):
    if type(inventory) is not Inventory or type(signature) is not bytes or len(signature)!=32:
        raise ValueError('inventory signature shape')
    if type(documents) is not tuple or len(documents)!=len(inventory.assets):
        raise ValueError('document census')
    if type(submissions) is not tuple or len(submissions)!=2:
        raise ValueError('review census')
    rows=[]
    for att,sig,doc in submissions:
        if type(att) is not Attestation or type(sig) is not bytes or len(sig)!=32:
            raise ValueError('review signature shape')
        rows.append(dict(attestation=json.loads(att.canonical()),signature=sig.hex(),
                         document=bounded(doc,MAX_EVIDENCE).hex()))
    return bounded(canonical(dict(schema='mc-signed-review-capsule-v1',
        inventory=json.loads(inventory.canonical()),inventory_signature=signature.hex(),
        documents=[bounded(d,MAX_DOCUMENT).hex() for d in documents],reviews=rows,
        publication='HOLD')),MAX_CAPSULE)


def unhex(value, limit):
    if type(value) is not str or not 2 <= len(value) <= 2*limit:
        raise ValueError('encoded byte bounds')
    try:
        raw=bytes.fromhex(value)
    except ValueError as exc:
        raise ValueError('invalid encoded bytes') from exc
    if raw.hex()!=value:
        raise ValueError('noncanonical encoded bytes')
    return raw


def decode_capsule(data, *, expected_sha256):
    """Decode typed submissions using an independent archive pin.

    Authentication is the caller's existing inventory/review verifier's job.
    No signing, key storage, or production authorization occurs here.
    """
    match(bounded(data,MAX_CAPSULE),expected_sha256)
    obj=json.loads(data)
    if type(obj) is not dict or set(obj)!={'schema','inventory','inventory_signature','documents','reviews','publication'} or obj['schema']!='mc-signed-review-capsule-v1' or obj['publication']!='HOLD':
        raise ValueError('capsule envelope')
    inv=obj['inventory']
    if type(inv) is not dict or type(inv.get('assets')) is not list or not 1<=len(inv['assets'])<=MAX_ASSETS:
        raise ValueError('inventory census')
    assets=[]
    for row in inv['assets']:
        if type(row) is not dict or set(row)!={'role','asset_sha256','document_sha256','fixture_status'}:
            raise ValueError('inventory row')
        assets.append((row['role'],row['asset_sha256'],row['document_sha256'],row['fixture_status']))
    inventory=Inventory(inv.get('issuer'),inv.get('context'),inv.get('derivative_evidence_sha256'),tuple(assets))
    if canonical(inv)!=inventory.canonical():
        raise ValueError('inventory body mismatch')
    signature=unhex(obj['inventory_signature'],32)
    if type(obj['documents']) is not list or len(obj['documents'])!=len(assets):
        raise ValueError('document census')
    documents=tuple(unhex(d,MAX_DOCUMENT) for d in obj['documents'])
    if type(obj['reviews']) is not list or len(obj['reviews'])!=2:
        raise ValueError('review census')
    submissions=[]
    for row in obj['reviews']:
        if type(row) is not dict or set(row)!={'attestation','signature','document'} or type(row['attestation']) is not dict:
            raise ValueError('review row')
        a=row['attestation']
        att=Attestation(a.get('role'),a.get('issuer'),a.get('context'),a.get('candidate_evidence_sha256'),a.get('evidence_sha256'),a.get('verdict'))
        if canonical(a)!=att.canonical():
            raise ValueError('attestation body mismatch')
        submissions.append((att,unhex(row['signature'],32),unhex(row['document'],MAX_EVIDENCE)))
    result=(inventory,signature,documents,tuple(submissions))
    if encode_capsule(*result)!=data:
        raise ValueError('capsule canonical mismatch')
    return result
