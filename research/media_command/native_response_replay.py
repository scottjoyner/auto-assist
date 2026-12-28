"""MC-014M.2: reauthenticate a pinned dispatch response recovered from SQLite.

The caller supplies independently trusted current head, scope, response and
attestation pins. This is offline fixture replay, not head discovery, a media
or rights audit, production authentication or an atomic cross-system fence.
"""
import json

import native_response_journal as journal
from narration_binding import canonical, digest, gates, match, pin
from review_gate_evidence import _verify_attestations


def recover_authenticated(path, submissions, *, expected_head_sequence,
                          expected_head_sha256, expected_scope_sha256,
                          expected_evidence_sha256, expected_context,
                          expected_issuers, expected_attestation_sha256,
                          key_for_reviewer):
    """Return only exact recovered evidence reauthenticated against caller policy."""
    if type(expected_head_sequence) is not int or not 0 <= expected_head_sequence <= 128:
        raise ValueError('invalid trusted review sequence')
    pin(expected_head_sha256)
    raw = journal.recover(path, expected_scope_sha256=expected_scope_sha256,
                          expected_evidence_sha256=expected_evidence_sha256)
    scope = json.loads(raw)['scope']
    review = scope.get('review_scope')
    if (type(review) is not dict or review.get('schema') != 'mc-native-delivery-gate-scope-v1' or
            type(review.get('review_sequence')) is not int or
            review['review_sequence'] != expected_head_sequence or
            review.get('review_head_sha256') != expected_head_sha256):
        raise ValueError('current review head mismatch')
    gates(review)
    match(canonical(review), scope.get('review_scope_sha256'))
    rows, disposition = _verify_attestations(submissions, expected_scope_sha256,
        expected_context, expected_issuers, expected_attestation_sha256, key_for_reviewer)
    for row, task in zip(rows, scope['tasks'], strict=True):
        if row['role'] != task['role']:
            raise ValueError('response task role mismatch')
        row['task_sha256'] = task['task_sha256']
    reconstructed = canonical(dict(schema='mc-native-dispatch-response-evidence-v1',
        scope=scope, scope_sha256=digest(canonical(scope)), context=expected_context,
        checks=rows, fixture_disposition=disposition, human_approved=False, **journal.GATES))
    if reconstructed != raw:
        raise ValueError('authenticated response replay mismatch')
    return raw
