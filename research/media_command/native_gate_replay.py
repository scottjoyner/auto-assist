"""MC-014L: offline replay of an already audited native delivery gate record.

Caller must retain the current, media-audited scope and evidence pins outside
this record. This authenticates fixture statements, not media, review history,
rights inventory, privacy clearance or publication authority.
"""
from narration_binding import bounded, canonical, digest, gates, match, record
from review_gate_evidence import _verify_attestations


def replay(scope, evidence, submissions, *, expected_scope_sha256,
           expected_evidence_sha256, expected_context, expected_issuers,
           expected_attestation_sha256, key_for_reviewer):
    """Reconstruct the MC-014K record from independently pinned inputs.

    No media decoder, database, or network is used. A trusted current scope pin
    is essential; a pin computed from an untrusted or stale record is not proof.
    """
    match(bounded(scope, 32768), expected_scope_sha256)
    obj = record(scope, 'mc-native-delivery-gate-scope-v1')
    gates(obj)
    match(bounded(evidence, 32768), expected_evidence_sha256)
    rows, disposition = _verify_attestations(
        submissions, expected_scope_sha256, expected_context, expected_issuers,
        expected_attestation_sha256, key_for_reviewer)
    observed = canonical(dict(schema='mc-native-delivery-gate-evidence-v1',
        scope=obj, scope_sha256=digest(scope), context=expected_context,
        checks=rows, fixture_disposition=disposition, publication='HOLD',
        privacy='PENDING', rights='UNVERIFIED', human_approved=False))
    if observed != evidence:
        raise ValueError('native gate evidence replay mismatch')
    return observed
