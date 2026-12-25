"""MC-012D: exact synthetic rights inventory for a redacted narrated derivative."""
from dataclasses import dataclass
import hmac

from narration_binding import bounded, canonical, digest, gates, match, pin, record, select, MAX_SOURCES
from review_gate_evidence import label

DOMAIN = b'MC-RIGHTS-INVENTORY-V1\0'
ROLES = ('video-source', 'narration-plan', 'speech-segment-1', 'speech-segment-2')
STATUSES = ('FIXTURE_DOCUMENTED', 'BLOCKED', 'INCONCLUSIVE')
MAX_DOCUMENT = 4096
MAX_ASSETS = MAX_SOURCES + 3


def required_assets(parent, binding, catalog, plan, redaction, *, expected_parent_sha256,
                    expected_redaction_sha256):
    """Reconcile trusted prior evidence; conservatively include every selected alias.

    Parent and redaction pins must come from actual prior verification. The fixed
    narrated fixture has no separate music or overlay track. This is not a general
    media dependency discovery mechanism.
    """
    match(bounded(parent, 32768), expected_parent_sha256)
    match(bounded(redaction, 32768), expected_redaction_sha256)
    p = record(parent, 'mc-narrated-candidate-v1')
    r = record(redaction, 'mc-narrated-redaction-v1')
    gates(p)
    gates(r)
    match(bounded(binding, 32768), p.get('binding_sha256'))
    b = record(binding, 'mc-narration-binding-v1')
    gates(b)
    for parent_field, binding_field in (('witnessed_package_sha256','witnessed_sha256'),
            ('candidate_id','candidate_id'), ('artifact_sha256','artifact_sha256'),
            ('captions_sha256','captions_sha256'), ('pcm_sha256','pcm_sha256'),
            ('narration_manifest_sha256','narration_sha256')):
        if pin(p.get(parent_field)) != pin(b.get(binding_field)):
            raise ValueError('rights parent binding mismatch')
    if (p.get('caption_origin') != 'SCRIPTED_SYNTHETIC_NOT_ASR' or
            b.get('caption_origin') != p['caption_origin']):
        raise ValueError('unsupported narration provenance')
    if (r.get('candidate_evidence_sha256') != expected_parent_sha256 or
            r.get('original_candidate_id') != p['candidate_id'] or
            r.get('captions_sha256') != p['captions_sha256'] or r.get('pcm_sha256') != p['pcm_sha256'] or
            pin(r.get('derivative_candidate_id')) == p['candidate_id'] or
            pin(r.get('derivative_sha256')) == p['artifact_sha256'] or
            r.get('editorial') != 'FRESH_REVIEW_REQUIRED'):
        raise ValueError('rights derivative lineage mismatch')
    pin(r.get('visual_evidence_sha256'))
    pin(r.get('mask_sha256'))
    if any(r.get(field) != value for field, value in (
            ('visual_check', 'FIXTURE_EXACT'), ('audio_check', 'FIXTURE_EXACT'),
            ('metadata_check', 'NOT_CHECKED'), ('coverage_check', 'NOT_CHECKED'))):
        raise ValueError('rights redaction scope mismatch')
    match(bounded(catalog, 32768), b.get('catalog_sha256'))
    c = record(catalog, 'mc-preview-batch-v1')
    if c.get('publication') != 'HOLD':
        raise ValueError('catalog publication mismatch')
    candidate = select(c.get('candidates'), 'candidate_id', p['candidate_id'])
    gates(candidate)
    aliases = candidate.get('source_aliases')
    if type(aliases) is not list or not 1 <= len(aliases) <= MAX_SOURCES:
        raise ValueError('rights alias bounds')
    sources = [pin(a) for a in aliases]
    if (sources != sorted(set(sources)) or sources[0] != pin(b.get('representative')) or
            sources[0] != candidate.get('representative') or
            pin(b.get('preview_sha256')) != pin(candidate.get('artifact_sha256'))):
        raise ValueError('rights representative mismatch')
    for source in sources:
        row = select(c.get('sources'), 'source_sha256', source)
        if row.get('decoded_sha256') != p['candidate_id']:
            raise ValueError('rights alias lineage mismatch')
        if source == sources[0] and row.get('artifact_sha256') != b['preview_sha256']:
            raise ValueError('rights preview lineage mismatch')
    match(bounded(plan, 4096), p.get('plan_sha256'))
    speech = record(plan, 'mc-narration-plan-v1')
    cues = speech.get('cues')
    if (speech.get('sample_rate') != 22050 or speech.get('samples') != 44100 or
            speech.get('pcm_sha256') != p['pcm_sha256'] or type(cues) is not list or len(cues) != 2):
        raise ValueError('rights narration plan mismatch')
    segments = []
    for index, (cue, text) in enumerate(zip(cues, ('Hello.', 'Goodbye.'), strict=True)):
        if (type(cue) is not dict or cue.get('text') != text or cue.get('start_ms') != index*1000 or
                type(cue.get('end_ms')) is not int or not index*1000 < cue['end_ms'] <= (index+1)*1000):
            raise ValueError('rights speech cue mismatch')
        segments.append(pin(cue.get('segment_sha256')))
    return tuple(sorted([('video-source', source) for source in sources] +
                        [('narration-plan', digest(plan)), ('speech-segment-1', segments[0]),
                         ('speech-segment-2', segments[1])]))


@dataclass(frozen=True)
class Inventory:
    issuer: str
    context: str
    derivative_evidence_sha256: str
    assets: tuple[tuple[str, str, str, str], ...]  # role, asset pin, document pin, status

    def canonical(self):
        if type(self.assets) is not tuple or not 1 <= len(self.assets) <= MAX_ASSETS:
            raise ValueError('rights inventory bounds')
        rows, seen = [], set()
        for entry in self.assets:
            if type(entry) is not tuple or len(entry) != 4:
                raise ValueError('typed rights asset required')
            role, asset, document, status = entry
            if type(role) is not str or role not in ROLES or type(status) is not str or status not in STATUSES:
                raise ValueError('invalid rights fixture role or status')
            key = (role, pin(asset))
            if key in seen:
                raise ValueError('duplicate rights asset')
            seen.add(key)
            rows.append(dict(role=role, asset_sha256=asset, document_sha256=pin(document), fixture_status=status))
        return canonical(dict(schema='mc-rights-inventory-v1', issuer=label(self.issuer), context=label(self.context),
                              derivative_evidence_sha256=pin(self.derivative_evidence_sha256),
                              purpose='FIXTURE_REVIEW_ONLY', assets=sorted(rows,key=lambda row:(row['role'],row['asset_sha256'])),
                              publication='HOLD', rights='UNVERIFIED'))


def sign(inventory, key):
    if type(inventory) is not Inventory or type(key) is not bytes or len(key) != 32:
        raise ValueError('invalid rights fixture inventory or key')
    return hmac.digest(key, DOMAIN + inventory.canonical(), 'sha256')


def verify_inventory(parent, binding, catalog, plan, redaction, inventory, signature, documents, *,
                     expected_parent_sha256, expected_redaction_sha256, expected_inventory_sha256,
                     expected_issuer, expected_context, key_for_issuer):
    """Authenticate exact inventory and bounded evidence bytes. No legal clearance."""
    required = required_assets(parent, binding, catalog, plan, redaction,
                               expected_parent_sha256=expected_parent_sha256,
                               expected_redaction_sha256=expected_redaction_sha256)
    if (type(inventory) is not Inventory or (inventory.issuer, inventory.context, inventory.derivative_evidence_sha256) !=
            (label(expected_issuer), label(expected_context), expected_redaction_sha256)):
        raise ValueError('rights inventory scope mismatch')
    body = inventory.canonical()
    match(body, expected_inventory_sha256)
    entries = sorted(inventory.assets)
    if tuple((role, asset) for role, asset, _, _ in entries) != required:
        raise ValueError('rights asset census mismatch')
    if type(documents) is not tuple or len(documents) != len(entries):
        raise ValueError('rights document census mismatch')
    # Documents correspond to sorted (role, asset) entries. Each exact byte string is bounded.
    for data, (_, _, doc_pin, _) in zip(documents, entries, strict=True):
        match(bounded(data, MAX_DOCUMENT), doc_pin)
    if type(signature) is not bytes or len(signature) != 32 or not hmac.compare_digest(
            signature, sign(inventory, key_for_issuer(expected_issuer))):
        raise ValueError('rights inventory authentication failed')
    disposition = 'FIXTURE_DOCUMENTED' if all(e[3] == 'FIXTURE_DOCUMENTED' for e in entries) else 'REVIEW_REQUIRED'
    return canonical(dict(schema='mc-rights-inventory-evidence-v1', issuer=expected_issuer, context=expected_context,
                          parent_evidence_sha256=expected_parent_sha256, redaction_evidence_sha256=expected_redaction_sha256,
                          inventory_sha256=expected_inventory_sha256, signature_sha256=digest(signature),
                          assets=[dict(role=role, asset_sha256=asset, document_sha256=doc, fixture_status=status)
                                  for role,asset,doc,status in entries], fixture_disposition=disposition,
                          publication='HOLD', privacy='PENDING', rights='UNVERIFIED'))
