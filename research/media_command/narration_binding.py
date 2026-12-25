"""MC-011E.1: bind verified scripted narration to a witnessed review candidate.

This is a post-verification bridge, not a witness or media verifier. Trusted
caller policy supplies a retained verified-witness pin and an independent
narration verifier bound to the expected immutable speech plan.
"""
import hashlib
import hmac
import json
import re

MAX_MEDIA = 2 * 1024 * 1024
MAX_RECORD = 32768
MAX_CAPTIONS = 4096
MAX_SOURCES = 8
GATES = {'publication': 'HOLD', 'privacy': 'PENDING', 'rights': 'UNVERIFIED'}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('ascii')


def pin(value):
    if type(value) is not str or not re.fullmatch('[0-9a-f]{64}', value):
        raise ValueError('invalid SHA-256 pin')
    return value


def bounded(data, limit):
    if type(data) is not bytes or not 1 <= len(data) <= limit:
        raise ValueError('binding byte bounds')
    return data


def match(data, expected):
    if not hmac.compare_digest(digest(data), pin(expected)):
        raise ValueError('binding digest mismatch')


def record(data, schema):
    bounded(data, MAX_RECORD)
    try:
        obj = json.loads(data.decode('ascii'))
        if type(obj) is not dict or obj.get('schema') != schema or canonical(obj) != data:
            raise ValueError('noncanonical or wrong-schema binding record')
    except (UnicodeError, RecursionError, TypeError) as exc:
        raise ValueError('invalid binding record') from exc
    return obj


def gates(obj):
    if any(obj.get(k) != v for k, v in GATES.items()):
        raise ValueError('binding gates must remain HOLD/PENDING/UNVERIFIED')


def select(rows, key, identity):
    if type(rows) is not list or not 1 <= len(rows) <= MAX_SOURCES:
        raise ValueError('catalog row bounds')
    seen = set()
    found = None
    for row in rows:
        if type(row) is not dict:
            raise ValueError('invalid catalog row')
        value = pin(row.get(key))
        if value in seen:
            raise ValueError('duplicate catalog identity')
        seen.add(value)
        if value == identity:
            found = row
    if found is None:
        raise ValueError('candidate or representative absent')
    return found


def bind_narration(witnessed_manifest, package_manifest, catalog, preview, artifact,
                   captions, narration_manifest, *, expected_witnessed_sha256,
                   expected_candidate, expected_narration_sha256, expected_pcm_sha256,
                   verify_narration):
    """Return canonical HOLD evidence after exact lineage and media verification.

    The witnessed manifest must already have been authenticated and verified by
    caller policy; a self-computed pin is not proof. verify_narration receives
    immutable preview/artifact/caption/manifest bytes and the selected preview
    pin, and must verify against the trusted speech plan and return PCM SHA-256.
    No decoder sandbox, approval, writes, synthesis or publication occurs here.
    """
    for data in (preview, artifact):
        bounded(data, MAX_MEDIA)
    bounded(captions, MAX_CAPTIONS)
    for data in (witnessed_manifest, package_manifest, catalog, narration_manifest):
        bounded(data, MAX_RECORD)
    candidate_id = pin(expected_candidate)
    pcm_pin = pin(expected_pcm_sha256)
    match(witnessed_manifest, expected_witnessed_sha256)
    match(narration_manifest, expected_narration_sha256)
    witness = record(witnessed_manifest, 'mc-witnessed-package-v1')
    gates(witness)
    match(package_manifest, witness.get('package_sha256'))
    package = record(package_manifest, 'mc-review-package-v1')
    gates(package)
    match(catalog, package.get('catalog_sha256'))
    batch = record(catalog, 'mc-preview-batch-v1')
    if batch.get('publication') != 'HOLD':
        raise ValueError('catalog publication must remain HOLD')
    candidate = select(batch.get('candidates'), 'candidate_id', candidate_id)
    gates(candidate)
    representative = pin(candidate.get('representative'))
    aliases = candidate.get('source_aliases')
    if type(aliases) is not list or not 1 <= len(aliases) <= MAX_SOURCES:
        raise ValueError('candidate alias bounds')
    alias_pins = [pin(a) for a in aliases]
    if alias_pins != sorted(set(alias_pins)) or representative != alias_pins[0]:
        raise ValueError('candidate representative mismatch')
    source = select(batch.get('sources'), 'source_sha256', representative)
    preview_pin = pin(candidate.get('artifact_sha256'))
    if (source.get('decoded_sha256') != candidate_id or source.get('artifact_sha256') != preview_pin or
            pin(source.get('thumbnail_sha256')) != pin(candidate.get('thumbnail_sha256')) or
            type(source.get('artifact_bytes')) is not int or source['artifact_bytes'] != len(preview)):
        raise ValueError('candidate lineage mismatch')
    match(preview, preview_pin)
    narration = record(narration_manifest, 'mc-scripted-narration-v1')
    gates(narration)
    if (narration.get('caption_origin') != 'SCRIPTED_SYNTHETIC_NOT_ASR' or
            narration.get('sample_rate') != 22050 or narration.get('samples') != 44100 or
            narration.get('preview_sha256') != preview_pin or narration.get('pcm_sha256') != pcm_pin):
        raise ValueError('narration plan binding mismatch')
    match(artifact, narration.get('artifact_sha256'))
    match(captions, narration.get('captions_sha256'))
    verified = verify_narration(preview, artifact, captions, narration_manifest, preview_pin=preview_pin)
    if not hmac.compare_digest(pin(verified), pcm_pin):
        raise ValueError('verified PCM mismatch')
    return canonical(dict(schema='mc-narration-binding-v1', witnessed_sha256=expected_witnessed_sha256,
                          package_sha256=digest(package_manifest), catalog_sha256=digest(catalog),
                          candidate_id=candidate_id, representative=representative,
                          preview_sha256=preview_pin, artifact_sha256=digest(artifact),
                          captions_sha256=digest(captions), narration_sha256=expected_narration_sha256,
                          pcm_sha256=pcm_pin, caption_origin='SCRIPTED_SYNTHETIC_NOT_ASR', **GATES))
