"""MC-014K: bind existing role attestations to an audited native delivery snapshot.

Fixture statements only. Not legal clearance, privacy detection or publication.
The caller retains independent package, snapshot, head and attestation pins.
"""
import json
from narration_binding import canonical, digest, pin, match, bounded
from review_gate_evidence import _verify_attestations
import media_review_decisions as core
import media_delivery_snapshot as delivery


def scope(snapshot, master, parent_manifest, package, *, expected_snapshot_sha256,
          expected_head, expected_candidate, **pins):
    if type(expected_head) is not core.Head:
        raise ValueError('trusted review head required')
    candidate=pin(expected_candidate)
    state=delivery.restore(snapshot, master, parent_manifest, package,
                           expected_sha256=expected_snapshot_sha256,
                           expected_head=expected_head, **pins)
    if state.publication!='HOLD' or len(state.decisions)!=1 or state.decisions[0][0]!=candidate:
        raise ValueError('delivery candidate scope mismatch')
    return canonical(dict(schema='mc-native-delivery-gate-scope-v1',
        candidate_id=candidate, master_sha256=pin(pins['master_pin']),
        parent_manifest_sha256=pin(pins['parent_pin']),
        delivery_manifest_sha256=pin(pins['record_pin']),
        package_sha256=pin(pins['package_pin']), snapshot_sha256=pin(expected_snapshot_sha256),
        review_sequence=state.head.sequence, review_head_sha256=state.head.sha256,
        editorial_decision=state.decisions[0][1], publication='HOLD',
        privacy='PENDING', rights='UNVERIFIED'))


def verify(snapshot, master, parent_manifest, package, submissions, *,
           expected_snapshot_sha256, expected_head, expected_candidate,
           expected_scope_sha256, expected_context, expected_issuers,
           expected_attestation_sha256, key_for_reviewer, **pins):
    """Re-audit media and review history, then authenticate scoped evidence.

    All documents are opaque fixture evidence. Distinct role keys and issuers
    are supplied by caller policy, not by the package or the submissions.
    """
    pin(expected_scope_sha256)
    raw=scope(snapshot,master,parent_manifest,package,
              expected_snapshot_sha256=expected_snapshot_sha256,
              expected_head=expected_head,expected_candidate=expected_candidate,**pins)
    match(bounded(raw,32768),expected_scope_sha256)
    rows,disposition=_verify_attestations(submissions,expected_scope_sha256,
        expected_context,expected_issuers,expected_attestation_sha256,key_for_reviewer)
    return canonical(dict(schema='mc-native-delivery-gate-evidence-v1',
        scope=json.loads(raw),scope_sha256=digest(raw),context=expected_context,
        checks=rows,fixture_disposition=disposition,publication='HOLD',
        privacy='PENDING',rights='UNVERIFIED',human_approved=False))
