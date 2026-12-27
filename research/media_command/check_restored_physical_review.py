"""MC-FLEET-002: offline replay of the retained MC-012F.2B synthetic fixture."""
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

from check_redaction_metadata_chain import decode, probe, refuse
from metadata_policy import verify_metadata
from narration_binding import canonical, digest, GATES
from narrated_redaction import verify_narrated_redaction
from privacy_pixels import Mask
from review_gate_evidence import Attestation, sign
from rights_inventory import Inventory, required_assets, sign as sign_inventory, verify_inventory
from unified_review import review_target, verify_unified_reviews

MANIFEST = '8cf29d1d1f931d47b681288d73bb3e4b7784dd00136e7cd99ee40f61365da1d2'
TARGET = '790bc58e84cfcf07758348bc02a4397c82b3d0c18f39ff61d22d5bae3dda0ca6'
RECEIPT = 'cca922cf40246fa0a390594812004cdcb10c15a6044ba342c47f52b396d82520'
NAMES = frozenset(('binding.bin','captions.bin','catalog.bin','clean.mp4','inventory.bin',
    'journal.db','metadata.bin','original.mp4','original.pcm','original.yuv','parent.bin',
    'plan.bin','portable.mp4','probe.bin','receipt.bin','redaction.bin','rights.bin','tagged.mp4','target.bin'))
ROOT_NAMES = frozenset(('check_physical_unified_review.py','ffmpeg8-baseline-failure.log',
    'physical-results.log','regression-results.log','TESTED-PARENT'))


def require(value, message):
    if not value:
        raise ValueError(message)


def load(root):
    """Exact externally pinned archive manifest and bounded known file census."""
    raw = (root/'SHA256SUMS').read_bytes()
    require(digest(raw) == MANIFEST, 'manifest pin mismatch')
    expected = {'./physical-fixture/'+n for n in NAMES} | {'./'+n for n in ROOT_NAMES}
    rows = {}
    for line in raw.decode('ascii').splitlines():
        sha, name = line.split('  ', 1)
        require(name in expected and name not in rows, 'manifest census mismatch')
        path = root/name
        require(path.is_file() and not path.is_symlink() and path.stat().st_size <= 2*1024*1024,
                'fixture file bounds')
        data = path.read_bytes()
        require(digest(data) == sha, 'archived file pin mismatch')
        rows[name] = data
    require(set(rows) == expected, 'manifest census mismatch')
    return {n:rows['./physical-fixture/'+n] for n in NAMES}


def replay(root):
    files = load(root)
    folder = root/'physical-fixture'
    def b(name):
        return files[name+'.bin']
    source, derivative = files['original.mp4'], files['portable.mp4']
    paths = {source:folder/'original.mp4', derivative:folder/'portable.mp4'}
    require(decode(paths[source]) == (files['original.yuv'],digest(files['original.pcm'])),
            'source decode mismatch')
    require(decode(folder/'clean.mp4') == decode(paths[derivative]), 'portable decode mismatch')
    mask = Mask(8,10,16,12)
    def red(data, captions):
        return verify_narrated_redaction(b('parent'),source,data,captions,mask,
            expected_candidate_sha256=digest(b('parent')),
            expected_mask_sha256=digest(mask.body(digest(b('parent')))),
            expected_derivative_sha256=digest(data),decode_mux=lambda raw:decode(paths[raw]))
    redaction = red(derivative,b('captions'))
    require(redaction == b('redaction'), 'redaction replay mismatch')
    metadata = verify_metadata(redaction,derivative,expected_redaction_sha256=digest(b('redaction')),
                               probe=lambda raw:probe(paths[raw]))
    require(metadata == b('metadata'), 'metadata replay mismatch')
    context, issuer = 'physical-round-001', 'inventory-fixture'
    lineage = (b('parent'),b('binding'),b('catalog'),b('plan'),redaction)
    parent_policy = dict(expected_parent_sha256=digest(b('parent')),
                         expected_redaction_sha256=digest(b('redaction')))
    assets = required_assets(*lineage,**parent_policy)
    documents = tuple(('synthetic declaration '+role+' '+asset).encode() for role,asset in assets)
    inv = Inventory(issuer,context,digest(redaction),
        tuple((role,asset,digest(doc),'FIXTURE_DOCUMENTED') for (role,asset),doc in zip(assets,documents,strict=True)))
    require(inv.canonical() == b('inventory'), 'inventory replay mismatch')
    # Public deterministic fixture keys and regenerated declarations, not original signed submissions.
    rights = verify_inventory(*lineage,inv,sign_inventory(inv,b'i'*32),documents,
        **parent_policy,expected_inventory_sha256=digest(b('inventory')),expected_issuer=issuer,
        expected_context=context,key_for_issuer=lambda _:b'i'*32)
    require(rights == b('rights'), 'rights replay mismatch')
    inputs = dict(parent=b('parent'),redaction=redaction,derivative=derivative,captions=b('captions'),
                  rights_evidence=rights,metadata_evidence=metadata)
    policy = dict(**parent_policy,expected_rights_sha256=digest(b('rights')),
        expected_metadata_sha256=digest(b('metadata')),expected_rights_issuer=issuer,expected_context=context)
    target = review_target(**inputs,**policy)
    require(target == b('target') and digest(target) == TARGET, 'target replay mismatch')
    old = json.loads(b('receipt'))
    require(digest(b('receipt')) == RECEIPT, 'retained receipt pin mismatch')
    issuers, keys = ('privacy-fixture','rights-fixture'), (b'p'*32,b'r'*32)
    submissions = []
    for role, reviewer, key in zip(('privacy','rights'),issuers,keys,strict=True):
        doc = ('synthetic reviewer '+role).encode()
        att = Attestation(role,reviewer,context,TARGET,digest(doc),'FIXTURE_CLEAR')
        submissions.append((att,sign(att,key),doc))
    verify_policy = dict(expected_target_sha256=TARGET,expected_issuers=issuers,
        expected_attestation_sha256=tuple(row['attestation_sha256'] for row in old['checks']),
        key_for_reviewer=lambda role,reviewer:keys[issuers.index(reviewer)])
    receipt = verify_unified_reviews(**inputs,**policy,**verify_policy,submissions=tuple(submissions))
    require(receipt == b('receipt') and digest(receipt) == RECEIPT, 'receipt replay mismatch')
    require(all(old[k]==v for k,v in GATES.items()), 'receipt gates changed')
    dbpath = folder/'journal.db'
    db = sqlite3.connect(dbpath.resolve().as_uri()+'?mode=ro',uri=True,isolation_level=None)
    try:
        db.execute('BEGIN')
        require(db.execute('PRAGMA integrity_check').fetchall() == [('ok',)], 'journal integrity')
        require(db.execute('SELECT context,target,receipt_pin,receipt FROM rounds').fetchall() ==
                [(context,TARGET,RECEIPT,receipt)], 'journal receipt mismatch')
        require(db.execute('SELECT epoch,operation FROM review_intent').fetchall() ==
                [(3,None)], 'journal intent mismatch')
        require(db.execute('SELECT count(*) FROM review_intent_binding').fetchone() ==
                (0,), 'journal binding mismatch')
    finally:
        db.close()
    require(digest(dbpath.read_bytes()) == digest(files['journal.db']), 'journal bytes changed')
    refuse('altered-caption','digest mismatch',lambda:red(derivative,b('captions')+b'changed'))
    refuse('wrong-target-pin','digest mismatch',lambda:verify_unified_reviews(
        **inputs,**policy,**(verify_policy|dict(expected_target_sha256='0'*64)),submissions=tuple(submissions)))
    print(f'24/24 retained files verified; 4 rights assets={len(assets)}; 2 reviewer attestations reconstructed')
    print(f'redaction={digest(redaction)} metadata={digest(metadata)} rights={digest(rights)}')
    print(f'target={TARGET} receipt={RECEIPT}')
    print('5/5 replay evidence records byte-identical; journal read-only match; 2/2 negative controls refused; HOLD/PENDING/UNVERIFIED')


if __name__ == '__main__':
    replay(Path(sys.argv[1]).resolve())
