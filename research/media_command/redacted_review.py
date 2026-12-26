"""MC-012C.2: fresh fixture reviews bound to an exact redacted derivative."""
from narration_binding import bounded, canonical, gates, match, pin, record, MAX_MEDIA, MAX_CAPTIONS
from review_gate_evidence import _verify_attestations


def verified_redaction(parent, redaction, derivative, captions, *,
                       expected_parent_sha256, expected_redaction_sha256):
    """Validate exact parent/redaction pins, lineage and derivative bytes."""
    match(bounded(parent, 32768), expected_parent_sha256)
    match(bounded(redaction, 32768), expected_redaction_sha256)
    original = record(parent, 'mc-narrated-candidate-v1')
    revised = record(redaction, 'mc-narrated-redaction-v1')
    gates(original)
    gates(revised)
    for field in ('candidate_id', 'artifact_sha256', 'captions_sha256', 'pcm_sha256',
                  'witnessed_package_sha256', 'binding_sha256', 'plan_sha256', 'narration_manifest_sha256'):
        pin(original.get(field))
    for field in ('candidate_evidence_sha256', 'original_candidate_id', 'derivative_candidate_id',
                  'derivative_sha256', 'captions_sha256', 'pcm_sha256', 'visual_evidence_sha256', 'mask_sha256'):
        pin(revised.get(field))
    if (original.get('caption_origin') != 'SCRIPTED_SYNTHETIC_NOT_ASR' or
            revised['candidate_evidence_sha256'] != expected_parent_sha256 or
            revised['original_candidate_id'] != original['candidate_id'] or
            revised['captions_sha256'] != original['captions_sha256'] or
            revised['pcm_sha256'] != original['pcm_sha256'] or
            revised['derivative_candidate_id'] == original['candidate_id'] or
            revised['derivative_sha256'] == original['artifact_sha256']):
        raise ValueError('redacted review lineage mismatch')
    if any(revised.get(field) != value for field, value in (
            ('visual_check', 'FIXTURE_EXACT'), ('audio_check', 'FIXTURE_EXACT'),
            ('metadata_check', 'NOT_CHECKED'), ('coverage_check', 'NOT_CHECKED'),
            ('editorial', 'FRESH_REVIEW_REQUIRED'))):
        raise ValueError('redaction evidence scope mismatch')
    match(bounded(derivative, MAX_MEDIA), revised['derivative_sha256'])
    match(bounded(captions, MAX_CAPTIONS), revised['captions_sha256'])
    return original, revised


def verify_redacted_reviews(parent, redaction, derivative, captions, submissions, *,
                            expected_parent_sha256, expected_redaction_sha256, expected_context,
                            expected_issuers, expected_attestation_sha256, key_for_reviewer):
    """Accept only fresh role attestations scoped to the verified redaction pin.

    Both evidence pins must come from trusted prior verification. This bridge
    verifies lineage, exact bytes and reviewer assertions, not pixels, metadata,
    coverage, rights ownership or legal clearance. No inherited approval.
    """
    _, revised = verified_redaction(parent, redaction, derivative, captions,
                                   expected_parent_sha256=expected_parent_sha256,
                                   expected_redaction_sha256=expected_redaction_sha256)
    checks, disposition = _verify_attestations(submissions, expected_redaction_sha256, expected_context,
                                               expected_issuers, expected_attestation_sha256, key_for_reviewer)
    return canonical(dict(schema='mc-redacted-review-evidence-v1', context=expected_context,
                          parent_evidence_sha256=expected_parent_sha256,
                          redaction_evidence_sha256=expected_redaction_sha256,
                          candidate_id=revised['derivative_candidate_id'], artifact_sha256=revised['derivative_sha256'],
                          captions_sha256=revised['captions_sha256'], checks=checks,
                          fixture_disposition=disposition, editorial='FRESH_REVIEW_REQUIRED',
                          metadata_check='NOT_CHECKED', coverage_check='NOT_CHECKED',
                          publication='HOLD', privacy='PENDING', rights='UNVERIFIED'))
