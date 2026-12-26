"""MC-012F: bind fixture review signatures to a complete derivative evidence target."""
from narration_binding import bounded, canonical, digest, gates, match, pin, record, GATES
from metadata_policy import POLICY
from redacted_review import verified_redaction
from review_gate_evidence import label, _verify_attestations
from rights_inventory import MAX_ASSETS, ROLES, STATUSES


def review_target(parent, redaction, derivative, captions, rights_evidence, metadata_evidence, *,
                  expected_parent_sha256, expected_redaction_sha256, expected_rights_sha256,
                  expected_metadata_sha256, expected_rights_issuer, expected_context):
    """Compose retained, independently verified upstream evidence, not new clearance.

    All four expected pins must come from trusted prior verification. Never use
    hashes computed from untrusted submissions as the policy pins. The context
    identifies this review round; caller owns freshness/anti-replay state.
    """
    context, issuer = label(expected_context), label(expected_rights_issuer)
    original, revised = verified_redaction(parent, redaction, derivative, captions,
        expected_parent_sha256=expected_parent_sha256, expected_redaction_sha256=expected_redaction_sha256)
    match(bounded(rights_evidence, 32768), expected_rights_sha256)
    match(bounded(metadata_evidence, 32768), expected_metadata_sha256)
    rights = record(rights_evidence, 'mc-rights-inventory-evidence-v1')
    metadata = record(metadata_evidence, 'mc-metadata-evidence-v1')
    gates(rights)
    gates(metadata)
    if any(rights.get(k) != v for k,v in dict(issuer=issuer, context=context,
            parent_evidence_sha256=expected_parent_sha256,
            redaction_evidence_sha256=expected_redaction_sha256).items()):
        raise ValueError('rights evidence scope mismatch')
    pin(rights.get('inventory_sha256'))
    pin(rights.get('signature_sha256'))
    assets = rights.get('assets')
    if type(assets) is not list or not 4 <= len(assets) <= MAX_ASSETS:
        raise ValueError('rights evidence asset bounds')
    identities, statuses = [], []
    for row in assets:
        if type(row) is not dict or set(row) != {'role','asset_sha256','document_sha256','fixture_status'}:
            raise ValueError('invalid rights evidence asset')
        role, status = row['role'], row['fixture_status']
        if role not in ROLES or status not in STATUSES:
            raise ValueError('invalid rights evidence status or role')
        identities.append((role, pin(row['asset_sha256'])))
        pin(row['document_sha256'])
        statuses.append(status)
    if (identities != sorted(set(identities)) or
            any(sum(role == r for role,_ in identities) != 1 for r in ROLES[1:]) or
            not any(role == 'video-source' for role,_ in identities) or
            ('narration-plan', original['plan_sha256']) not in identities):
        raise ValueError('invalid rights evidence census')
    rights_disposition = 'FIXTURE_DOCUMENTED' if all(s == 'FIXTURE_DOCUMENTED' for s in statuses) else 'REVIEW_REQUIRED'
    if rights.get('fixture_disposition') != rights_disposition:
        raise ValueError('rights evidence disposition mismatch')
    if any(metadata.get(k) != v for k,v in dict(policy=POLICY,
            redaction_evidence_sha256=expected_redaction_sha256, candidate_id=revised['derivative_candidate_id'],
            artifact_sha256=revised['derivative_sha256'], metadata_check='FIXTURE_PROBE_ALLOWLIST',
            coverage_check='NOT_CHECKED', editorial='FRESH_REVIEW_REQUIRED').items()):
        raise ValueError('metadata evidence scope mismatch')
    pin(metadata.get('observation_sha256'))
    return canonical(dict(schema='mc-unified-review-target-v1', context=context,
        parent_evidence_sha256=expected_parent_sha256, redaction_evidence_sha256=expected_redaction_sha256,
        rights_evidence_sha256=expected_rights_sha256, metadata_evidence_sha256=expected_metadata_sha256,
        candidate_id=revised['derivative_candidate_id'], artifact_sha256=revised['derivative_sha256'],
        captions_sha256=revised['captions_sha256'], pcm_sha256=revised['pcm_sha256'],
        rights_disposition=rights_disposition, metadata_check=metadata['metadata_check'],
        coverage_check='NOT_CHECKED', editorial='FRESH_REVIEW_REQUIRED', **GATES))


def verify_unified_reviews(parent, redaction, derivative, captions, rights_evidence, metadata_evidence,
                           submissions, *, expected_target_sha256, expected_issuers,
                           expected_attestation_sha256, key_for_reviewer, **policy):
    """Rebuild exact review target from upstream records before authenticating reviewers."""
    target = review_target(parent, redaction, derivative, captions, rights_evidence, metadata_evidence, **policy)
    match(target, expected_target_sha256)
    obj = record(target, 'mc-unified-review-target-v1')
    checks, disposition = _verify_attestations(submissions, expected_target_sha256, obj['context'],
        expected_issuers, expected_attestation_sha256, key_for_reviewer)
    if obj['rights_disposition'] != 'FIXTURE_DOCUMENTED':
        disposition = 'REVIEW_REQUIRED'
    return canonical(dict(schema='mc-unified-review-evidence-v1', target_sha256=digest(target),
        context=obj['context'], candidate_id=obj['candidate_id'], artifact_sha256=obj['artifact_sha256'],
        captions_sha256=obj['captions_sha256'], checks=checks, fixture_disposition=disposition,
        coverage_check='NOT_CHECKED', editorial='FRESH_REVIEW_REQUIRED', **GATES))
