"""Independent physical fixture replay using saved submissions, never signing."""
import json
from pathlib import Path
import sys

from check_redaction_metadata_chain import decode, probe, refuse
from narration_binding import canonical, digest
from narrated_redaction import verify_narrated_redaction
from privacy_pixels import Mask
from metadata_policy import verify_metadata
from rights_inventory import verify_inventory
from signed_review_capsule import decode_capsule
from unified_review import verify_unified_reviews

def main(root, capsule_pin, receipt_pin):
    def b(n): return (root/(n+'.bin')).read_bytes()
    data=b('signed-submissions')
    source=(root/'original.mp4').read_bytes()
    artifact=(root/'portable.mp4').read_bytes()
    paths={source:root/'original.mp4',artifact:root/'portable.mp4'}
    parent=b('parent')
    mask=Mask(8,10,16,12)
    red=verify_narrated_redaction(parent,source,artifact,b('captions'),mask,
        expected_candidate_sha256=digest(parent),expected_mask_sha256=digest(mask.body(digest(parent))),
        expected_derivative_sha256=digest(artifact),decode_mux=lambda raw:decode(paths[raw]))
    if red!=b('redaction'): raise ValueError('redaction differs')
    meta=verify_metadata(red,artifact,expected_redaction_sha256=digest(red),probe=lambda raw:probe(paths[raw]))
    if meta!=b('metadata'): raise ValueError('metadata differs')
    receipt=b('receipt')
    if digest(receipt)!=receipt_pin: raise ValueError('receipt pin mismatch')
    old=json.loads(receipt)
    ctx='physical-round-001'
    issuers=('privacy-fixture','rights-fixture')
    keys=(b'p'*32,b'r'*32)
    lineage=(parent,b('binding'),b('catalog'),b('plan'),red)
    parent_policy=dict(expected_parent_sha256=digest(parent),expected_redaction_sha256=digest(red))
    def verify(raw, pin):
        inv,sig,docs,subs=decode_capsule(raw,expected_sha256=pin)
        rights=verify_inventory(*lineage,inv,sig,docs,**parent_policy,
            expected_inventory_sha256=digest(b('inventory')),expected_issuer='inventory-fixture',
            expected_context=ctx,key_for_issuer=lambda _:b'i'*32)
        if rights!=b('rights'): raise ValueError('rights replay differs')
        return verify_unified_reviews(parent,red,artifact,b('captions'),rights,meta,subs,
            **parent_policy,expected_rights_sha256=digest(b('rights')),expected_metadata_sha256=digest(meta),
            expected_rights_issuer='inventory-fixture',expected_context=ctx,
            expected_target_sha256=old['target_sha256'],expected_issuers=issuers,
            expected_attestation_sha256=tuple(row['attestation_sha256'] for row in old['checks']),
            key_for_reviewer=lambda role,issuer:keys[issuers.index(issuer)])
    if verify(data,capsule_pin)!=receipt: raise ValueError('receipt replay differs')
    refuse('wrong-capsule-pin','digest mismatch',lambda:verify(data,'0'*64))
    for name, mutate, reason in (
        ('inventory-signature',lambda o:o.update(inventory_signature='00'*32),'authentication'),
        ('review-signature',lambda o:o['reviews'][0].update(signature='00'*32),'authentication'),
        ('review-document',lambda o:o['reviews'][0].update(document='00'),'digest mismatch'),
        ('missing-review',lambda o:o['reviews'].pop(),'review census'),
        ('gate-escalation',lambda o:o.update(publication='OPEN'),'capsule envelope')):
        obj=json.loads(data)
        mutate(obj)
        raw=canonical(obj)
        refuse(name,reason,lambda:verify(raw,digest(raw)))
    print(f'capsule={capsule_pin} bytes={len(data)} receipt={receipt_pin}')
    print('1/1 saved-signature physical replay byte-identical; 6/6 negative controls refused; HOLD/PENDING/UNVERIFIED')

if __name__=='__main__':
    main(Path(sys.argv[1]).resolve(),sys.argv[2],sys.argv[3])
