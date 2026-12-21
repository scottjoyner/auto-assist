"""Portable registry metadata proofs, checked against a separately trusted key.

The signing authority must independently know the current head and respond to
fresh verifier challenges. No authority provisioning or signing happens here.
Proofs establish metadata ancestry, not availability of the underlying payloads.
"""
from contextlib import closing
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.exceptions import InvalidSignature
from historical_numeric_registry import connect,scan,GENESIS,MAX_VERSIONS
from historical_numeric_subgraph import canonical_archive,canonical_parse,sha,require,digest

DOMAIN=b'eapr-historical-registry-head-v1\0'


def export_ancestry(path,head,target):
    with closing(connect(path)) as c:
        c.execute('BEGIN');versions=scan(c,head)
        require(target in versions,'unknown proof target')
        events=[canonical_parse(raw,pin) for raw,pin in c.execute('SELECT event,event_sha256 FROM versions ORDER BY seq')]
    return canonical_archive(dict(schema='eapr.historical_registry_ancestry.v1',target=target,events=events,
                historical_only=True,production_admission=False))


def statement(registry_id,head,sequence,nonce):
    require(all(digest(x) for x in (registry_id,head,nonce)) and type(sequence) is int and 1<=sequence<=MAX_VERSIONS and head!=GENESIS,'head statement identity')
    return dict(schema='eapr.historical_registry_head.v1',registry_id=registry_id,head=head,sequence=sequence,
                nonce=nonce,historical_only=True,production_admission=False)


def verify_ancestry(proof_raw,proof_pin,signed,signature,public_key,*,registry_id,nonce,minimum_sequence,expected_target):
    require(type(public_key) is bytes and len(public_key)==32 and type(signature) is bytes and len(signature)==64,'signature identity')
    require(type(signed) is dict and signed==statement(registry_id,signed.get('head'),signed.get('sequence'),nonce)
            and signed['historical_only'] is True and signed['production_admission'] is False,'signed head scope')
    require(type(minimum_sequence) is int and 1<=minimum_sequence<=signed['sequence'],'head sequence rollback')
    try:Ed25519PublicKey.from_public_bytes(public_key).verify(signature,DOMAIN+canonical_archive(signed))
    except InvalidSignature as exc:raise ValueError('head signature mismatch') from exc
    proof=canonical_parse(proof_raw,proof_pin)
    require(set(proof)=={'schema','target','events','historical_only','production_admission'} and proof['schema']=='eapr.historical_registry_ancestry.v1'
            and proof['historical_only'] is True and proof['production_admission'] is False
            and digest(expected_target) and proof['target']==expected_target,'proof scope')
    events=proof['events'];require(type(events) is list and len(events)==signed['sequence'],'event inventory')
    versions={};last=GENESIS
    for seq,e in enumerate(events,1):
        require(type(e) is dict and set(e)=={'schema','seq','previous','version_id','version'} and e['schema']=='eapr.historical_registry_event.v1'
                and type(e['seq']) is int and e['seq']==seq and e['previous']==last,'event chain')
        v=e['version'];vid=e['version_id'];require(type(v) is dict and set(v)=={'schema','kind','parents','packet_sha256','checkpoint_sha256','reconciliation_sha256','historical_only','production_admission'}
              and v['schema']=='eapr.historical_registry_version.v1' and v['historical_only'] is True and v['production_admission'] is False
              and all(digest(v[k]) for k in ('packet_sha256','checkpoint_sha256','reconciliation_sha256'))
              and digest(vid) and vid==sha(canonical_archive(v)) and vid not in versions,'version identity')
        parents=v['parents'];require(type(parents) is list and len(parents)<=16 and all(digest(p) and p in versions for p in parents)
              and parents==sorted(set(parents)) and ((v['kind']=='root' and not parents) or (v['kind']=='merge' and parents)),'version ancestry')
        versions[vid]=v;last=sha(canonical_archive(e))
    require(last==signed['head'] and expected_target in versions,'signed head or target mismatch')
    needed=set();stack=[expected_target]
    while stack:
        vid=stack.pop()
        if vid not in needed:needed.add(vid);stack.extend(versions[vid]['parents'])
    return dict(schema='eapr.historical_registry_ancestry_verified.v1',registry_id=registry_id,head=last,sequence=len(events),
        target=expected_target,ancestry=[dict(id=vid,**v) for vid,v in versions.items() if vid in needed],
        historical_only=True,production_admission=False,payload_availability_verified=False)
