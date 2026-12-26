"""MC-012F.3B: authenticate a unified review before consuming its local round."""
from dataclasses import dataclass

from narration_binding import digest
from unified_review import verify_unified_reviews


@dataclass(frozen=True)
class Completion:
    status: str
    receipt: bytes
    receipt_sha256: str


def complete_verified_review(journal, parent, redaction, derivative, captions,
                             rights_evidence, metadata_evidence, submissions, *,
                             expected_target_sha256, expected_issuers,
                             expected_attestation_sha256, key_for_reviewer,
                             expected_parent_sha256, expected_redaction_sha256,
                             expected_rights_sha256, expected_metadata_sha256,
                             expected_rights_issuer, expected_context):
    """Use the actual verifier; no caller-supplied receipt or verifier callback.

    The caller is trusted to retain independent policy pins and register the
    target. Only the verifier output is hashed for the journal write. Retries
    reauthenticate; the journal fences concurrent completion. This is a local
    opt-in bridge, not an access boundary for direct Journal.complete calls.
    No clock, key revocation, production admission or legal clearance.
    """
    receipt = verify_unified_reviews(parent, redaction, derivative, captions,
        rights_evidence, metadata_evidence, submissions,
        expected_target_sha256=expected_target_sha256, expected_issuers=expected_issuers,
        expected_attestation_sha256=expected_attestation_sha256, key_for_reviewer=key_for_reviewer,
        expected_parent_sha256=expected_parent_sha256, expected_redaction_sha256=expected_redaction_sha256,
        expected_rights_sha256=expected_rights_sha256, expected_metadata_sha256=expected_metadata_sha256,
        expected_rights_issuer=expected_rights_issuer, expected_context=expected_context)
    receipt_pin = digest(receipt)
    status = journal.complete(receipt, expected_receipt_sha256=receipt_pin)
    return Completion(status, receipt, receipt_pin)
