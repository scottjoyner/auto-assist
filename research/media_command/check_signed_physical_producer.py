"""Synthetic physical MP4 -> redaction -> metadata -> fixture reviews -> journal."""
import argparse
import json
from pathlib import Path
import struct

from authenticated_review_completion import complete_verified_review
from check_redaction_metadata_chain import decode, encode, probe, redact, refuse, run
from metadata_policy import verify_metadata
from narration_binding import bounded, canonical, digest, GATES, MAX_MEDIA
from narrated_redaction import verify_narrated_redaction
from privacy_pixels import Mask, WIDTH, HEIGHT, FRAMES
from review_bound_intent import BoundIntentJournal
from review_gate_evidence import Attestation, sign
from rights_inventory import Inventory, required_assets, sign as sign_inventory, verify_inventory
from unified_review import review_target
from signed_review_capsule import encode_capsule


def portable_remux(source, out):
    # Strip inherited metadata at the muxer, not in the probe adapter.
    run('ffmpeg', '-nostdin', '-v', 'error', '-xerror',
        '-protocol_whitelist', 'file,pipe', '-i', str(source),
        '-map', '0:v:0', '-map', '0:a:0', '-c', 'copy',
        '-map_metadata', '-1', '-map_metadata:s:v:0', '-1',
        '-map_metadata:s:a:0', '-1', '-metadata:s:v:0', 'encoder=',
        '-map_chapters', '-1', '-fflags', '+bitexact', str(out))
    return out


def main(root):
    root.mkdir(parents=False, exist_ok=False)
    video = run('ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i',
                f'testsrc2=size={WIDTH}x{HEIGHT}:rate=10', '-frames:v', str(FRAMES),
                '-pix_fmt', 'yuv420p', '-threads', '1', '-f', 'rawvideo', 'pipe:1')
    pcm = b''.join(struct.pack('<h', (i % 100 - 50) * 100) for i in range(44100))
    captions = b'WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nHello.\n\n00:00:01.000 --> 00:00:02.000\nGoodbye.\n'
    original = encode(root, 'original', video, pcm)
    clean = redact(root, original, 'clean', 'black')
    portable = portable_remux(clean, root/'portable.mp4')
    if decode(original) != (video, digest(pcm)) or decode(clean) != decode(portable):
        raise RuntimeError('physical decode identity failed')
    source, derivative = (bounded(p.read_bytes(), MAX_MEDIA) for p in (original, portable))
    # Upstream custody/preview/narration witness shapes are synthetic, NOT authenticated.
    candidate, alias = digest(video), digest(source)
    preview, witness, narration = (digest(x) for x in (b'fixture preview', b'fixture witness', b'fixture narration'))
    catalog = canonical(dict(schema='mc-preview-batch-v1', publication='HOLD',
        candidates=[dict(candidate_id=candidate, representative=alias, source_aliases=[alias],
                         artifact_sha256=preview, **GATES)],
        sources=[dict(source_sha256=alias, decoded_sha256=candidate, artifact_sha256=preview)]))
    binding = canonical(dict(schema='mc-narration-binding-v1', witnessed_sha256=witness,
        candidate_id=candidate, artifact_sha256=digest(source), captions_sha256=digest(captions),
        pcm_sha256=digest(pcm), narration_sha256=narration, caption_origin='SCRIPTED_SYNTHETIC_NOT_ASR',
        catalog_sha256=digest(catalog), representative=alias, preview_sha256=preview, **GATES))
    plan = canonical(dict(schema='mc-narration-plan-v1', sample_rate=22050, samples=44100,
        pcm_sha256=digest(pcm), cues=[dict(start_ms=i*1000, end_ms=(i+1)*1000,
            text=text, segment_sha256=digest(pcm[i*44100:(i+1)*44100]))
            for i,text in enumerate(('Hello.', 'Goodbye.'))]))
    parent = canonical(dict(schema='mc-narrated-candidate-v1', candidate_id=candidate,
        artifact_sha256=digest(source), captions_sha256=digest(captions), pcm_sha256=digest(pcm),
        witnessed_package_sha256=witness, binding_sha256=digest(binding), plan_sha256=digest(plan),
        narration_manifest_sha256=narration, caption_origin='SCRIPTED_SYNTHETIC_NOT_ASR', **GATES))
    mask = Mask(8, 10, 16, 12)
    paths = {source:original, derivative:portable}

    def redact_evidence(path):
        data = bounded(path.read_bytes(), MAX_MEDIA)
        paths[data] = path
        return verify_narrated_redaction(parent, source, data, captions, mask,
            expected_candidate_sha256=digest(parent), expected_mask_sha256=digest(mask.body(digest(parent))),
            expected_derivative_sha256=digest(data), decode_mux=lambda raw:decode(paths[raw]))

    redaction = redact_evidence(portable)
    metadata = verify_metadata(redaction, derivative, expected_redaction_sha256=digest(redaction),
                               probe=lambda raw:probe(paths[raw]))
    context, issuer = 'physical-round-001', 'inventory-fixture'
    assets = required_assets(parent,binding,catalog,plan,redaction,
        expected_parent_sha256=digest(parent),expected_redaction_sha256=digest(redaction))
    documents = tuple(('synthetic declaration '+role+' '+asset).encode() for role,asset in assets)
    inventory = Inventory(issuer,context,digest(redaction),
        tuple((role,asset,digest(doc),'FIXTURE_DOCUMENTED') for (role,asset),doc in zip(assets,documents,strict=True)))
    inventory_key = b'i'*32  # public deterministic test key, never operational
    signature = sign_inventory(inventory,inventory_key)
    rights = verify_inventory(parent,binding,catalog,plan,redaction,inventory,signature,documents,
        expected_parent_sha256=digest(parent),expected_redaction_sha256=digest(redaction),
        expected_inventory_sha256=digest(inventory.canonical()),expected_issuer=issuer,
        expected_context=context,key_for_issuer=lambda _:inventory_key)
    inputs = dict(parent=parent,redaction=redaction,derivative=derivative,captions=captions,
                  rights_evidence=rights,metadata_evidence=metadata)
    policy = dict(expected_parent_sha256=digest(parent),expected_redaction_sha256=digest(redaction),
        expected_rights_sha256=digest(rights),expected_metadata_sha256=digest(metadata),
        expected_rights_issuer=issuer,expected_context=context)
    target = review_target(**inputs,**policy)
    target_pin = digest(target)
    issuers, keys = ('privacy-fixture','rights-fixture'), (b'p'*32,b'r'*32)
    submissions = []
    for role, reviewer, key in zip(('privacy','rights'),issuers,keys,strict=True):
        evidence = ('synthetic reviewer '+role).encode()
        att = Attestation(role,reviewer,context,target_pin,digest(evidence),'FIXTURE_CLEAR')
        submissions.append((att,sign(att,key),evidence))
    submissions = tuple(submissions)
    (root/'signed-submissions.bin').write_bytes(encode_capsule(inventory,signature,documents,submissions))
    verification = dict(expected_target_sha256=target_pin,expected_issuers=issuers,
        expected_attestation_sha256=tuple(digest(a.canonical()) for a,_,_ in submissions),
        key_for_reviewer=lambda role, reviewer:keys[issuers.index(reviewer)])
    j = BoundIntentJournal(root/'journal.db',lambda:100)
    try:
        j.register(context,target_pin,start=100,expiry=110)
        def complete(**changes):
            args = inputs|policy|verification|dict(submissions=submissions)
            return complete_verified_review(j,**(args|changes))
        att, _, evidence = submissions[1]
        refuse('bad-review-signature','authentication',lambda:complete(
            submissions=(submissions[0],(att,b'x'*32,evidence))))
        refuse('substituted-caption','digest mismatch',lambda:complete(captions=captions+b'changed'))
        refuse('stale-artifact','digest mismatch',lambda:complete(derivative=source))
        if j.db.execute('SELECT receipt FROM rounds').fetchone() != (None,) or j.binding() is not None:
            raise RuntimeError('rejected review consumed intent or receipt')
        result = complete()
        retry = complete()
        if (result.status,retry.status,result.receipt) != ('COMMITTED','ALREADY_COMMITTED',retry.receipt):
            raise RuntimeError('completion retry mismatch')
        receipt = json.loads(result.receipt)
        if receipt['fixture_disposition'] != 'FIXTURE_CLEAR' or any(receipt[k]!=v for k,v in GATES.items()):
            raise RuntimeError('receipt gate mismatch')
        if j.read(context,expected_receipt_sha256=result.receipt_sha256) != result.receipt or j.binding() is not None:
            raise RuntimeError('journal readback mismatch')
    finally:
        j.close()
    reopened = BoundIntentJournal(root/'journal.db',lambda:100)
    try:
        if reopened.read(context,expected_receipt_sha256=result.receipt_sha256) != result.receipt:
            raise RuntimeError('restart readback mismatch')
    finally:
        reopened.close()
    tagged = root/'tagged.mp4'
    run('ffmpeg','-nostdin','-v','error','-i',str(portable),'-map','0:v:0','-map','0:a:0',
        '-c','copy','-map_metadata','-1','-metadata','location=+00.0000+000.0000/',
        '-fflags','+bitexact',str(tagged))
    if decode(tagged) != decode(portable):
        raise RuntimeError('metadata-only negative control changed media')
    tagged_evidence = redact_evidence(tagged)
    refuse('location-tagged-derivative','metadata tag',lambda:verify_metadata(tagged_evidence,
        tagged.read_bytes(),expected_redaction_sha256=digest(tagged_evidence),probe=lambda raw:probe(paths[raw])))
    for name, data in dict(captions=captions,parent=parent,binding=binding,catalog=catalog,plan=plan,
        redaction=redaction,metadata=metadata,rights=rights,target=target,receipt=result.receipt,
        probe=probe(portable),inventory=inventory.canonical()).items():
        (root/(name+'.bin')).write_bytes(data)
    print(f'original={digest(source)} portable={digest(derivative)} bytes={len(derivative)}')
    print(f'frames={FRAMES} decoded_video_bytes={len(video)} pcm_samples={len(pcm)//2}')
    print(f'redaction={digest(redaction)} metadata={digest(metadata)} rights={digest(rights)}')
    print(f'target={target_pin} receipt={result.receipt_sha256}')
    print('1/1 physical synthetic chain accepted; 4/4 negative controls refused; exact retry and restart readback PASS; HOLD/PENDING/UNVERIFIED')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('output',type=Path)
    main(parser.parse_args().output.resolve())
