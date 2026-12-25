"""MC-012C.1: verify a new redacted narrated derivative; never clear privacy."""
import json

from narration_binding import bounded, canonical, digest, gates, match, pin, record, MAX_MEDIA
from privacy_pixels import Mask, RAW_BYTES, verify_redaction


def verify_narrated_redaction(candidate, original, derivative, captions, mask, *,
                               expected_candidate_sha256, expected_mask_sha256,
                               expected_derivative_sha256, decode_mux):
    """Trusted decoder returns (YUV420P frames, PCM SHA-256) after stream checks.

    The candidate must already be verified. Require exact original pixel identity,
    original/derivative audio identity, preserved caption bytes, and the upstream
    all-plane visual oracle. No metadata, detection coverage or legal clearance.
    """
    match(bounded(candidate, 32768), expected_candidate_sha256)
    obj = record(candidate, 'mc-narrated-candidate-v1')
    gates(obj)
    pixels, pcm = pin(obj.get('candidate_id')), pin(obj.get('pcm_sha256'))
    match(bounded(original, MAX_MEDIA), obj.get('artifact_sha256'))
    match(bounded(derivative, MAX_MEDIA), expected_derivative_sha256)
    match(bounded(captions, 4096), obj.get('captions_sha256'))
    if type(mask) is not Mask:
        raise ValueError('typed mask required')
    match(mask.body(expected_candidate_sha256), expected_mask_sha256)
    if original == derivative:
        raise ValueError('new derivative required')

    def checked(media):
        result = decode_mux(media)
        if type(result) is not tuple or len(result) != 2:
            raise ValueError('typed decoded mux required')
        raw, audio = result
        if type(raw) is not bytes or len(raw) != RAW_BYTES:
            raise ValueError('decoded frame bounds')
        if pin(audio) != pcm:
            raise ValueError('decoded audio binding mismatch')
        return raw

    before = checked(original)
    if digest(before) != pixels:
        raise ValueError('original pixel identity mismatch')
    after = checked(derivative)
    visual = verify_redaction(candidate, original, derivative, mask,
                              expected_candidate_sha256=expected_candidate_sha256,
                              expected_mask_sha256=expected_mask_sha256,
                              expected_redacted_sha256=expected_derivative_sha256,
                              decode_frames=lambda media: before if media == original else after)
    if before == after:
        raise ValueError('redaction must change decoded pixels')
    return canonical(dict(schema='mc-narrated-redaction-v1', candidate_evidence_sha256=expected_candidate_sha256,
                          original_candidate_id=pixels, derivative_candidate_id=digest(after),
                          derivative_sha256=expected_derivative_sha256, captions_sha256=digest(captions),
                          pcm_sha256=pcm, visual_evidence_sha256=digest(visual),
                          mask_sha256=expected_mask_sha256, visual_check=json.loads(visual)['visual_check'],
                          audio_check='FIXTURE_EXACT', metadata_check='NOT_CHECKED',
                          coverage_check='NOT_CHECKED', editorial='FRESH_REVIEW_REQUIRED',
                          publication='HOLD', privacy='PENDING', rights='UNVERIFIED'))
