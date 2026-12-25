"""MC-012B: scoped synthetic privacy/rights evidence, never publication approval."""
from dataclasses import dataclass
import hmac
import re

from narration_binding import canonical, digest, pin, bounded, match, record, gates

DOMAIN = b'MC-REVIEW-GATE-V1\x00'
ROLES = ('privacy', 'rights')
VERDICTS = ('FIXTURE_CLEAR', 'BLOCKED', 'INCONCLUSIVE')
MAX_EVIDENCE = 16384


def label(value):
    if type(value) is not str or not re.fullmatch(r'[A-Za-z0-9_.-]{1,128}', value):
        raise ValueError('invalid gate identity')
    return value


@dataclass(frozen=True)
class Attestation:
    role: str
    issuer: str
    context: str
    candidate_evidence_sha256: str
    evidence_sha256: str
    verdict: str

    def canonical(self):
        if type(self.role) is not str or self.role not in ROLES:
            raise ValueError('invalid gate role')
        if type(self.verdict) is not str or self.verdict not in VERDICTS:
            raise ValueError('invalid fixture verdict')
        return canonical(dict(schema='mc-review-gate-v1', role=self.role,
                              issuer=label(self.issuer), context=label(self.context),
                              candidate_evidence_sha256=pin(self.candidate_evidence_sha256),
                              evidence_sha256=pin(self.evidence_sha256),
                              verdict=self.verdict, publication='HOLD'))


def sign(attestation, key):
    if type(attestation) is not Attestation or type(key) is not bytes or len(key) != 32:
        raise ValueError('invalid gate attestation or fixture key')
    return hmac.digest(key, DOMAIN + attestation.canonical(), 'sha256')


def verify_gates(candidate_evidence, submissions, *, expected_candidate_evidence_sha256, expected_context,
                 expected_issuers, expected_attestation_sha256, key_for_reviewer):
    """Verify two role-scoped attestations over exact derivative and evidence pins.

    Policy supplies independently retained pins and role-specific fixture keys.
    Evidence bytes are opaque: this authenticates assertions, not actual privacy
    scans, ownership or licenses. Even two clear fixtures leave all gates HOLD.
    """
    match(bounded(candidate_evidence, 32768), expected_candidate_evidence_sha256)
    obj = record(candidate_evidence, 'mc-narrated-candidate-v1')
    gates(obj)
    for field in ('candidate_id', 'artifact_sha256', 'captions_sha256', 'witnessed_package_sha256',
                  'binding_sha256', 'plan_sha256', 'narration_manifest_sha256', 'pcm_sha256'):
        pin(obj.get(field))
    if obj.get('caption_origin') != 'SCRIPTED_SYNTHETIC_NOT_ASR':
        raise ValueError('unsupported caption origin')
    rows, disposition = _verify_attestations(submissions, expected_candidate_evidence_sha256,
                                             expected_context, expected_issuers,
                                             expected_attestation_sha256, key_for_reviewer)
    return canonical(dict(schema='mc-review-gate-evidence-v1', context=expected_context,
                          candidate_evidence_sha256=expected_candidate_evidence_sha256, candidate_id=obj['candidate_id'],
                          artifact_sha256=obj['artifact_sha256'], captions_sha256=obj['captions_sha256'],
                          checks=rows, fixture_disposition=disposition,
                          publication='HOLD', privacy='PENDING', rights='UNVERIFIED'))


def _verify_attestations(submissions, expected_candidate_evidence_sha256, expected_context,
                         expected_issuers, expected_attestation_sha256, key_for_reviewer):
    """Shared role authentication; callers must validate their evidence schema first."""
    label(expected_context)
    if (type(expected_issuers) is not tuple or len(expected_issuers) != 2 or
            type(expected_attestation_sha256) is not tuple or len(expected_attestation_sha256) != 2):
        raise ValueError('two role policies required')
    issuers = tuple(label(i) for i in expected_issuers)
    pins = tuple(pin(p) for p in expected_attestation_sha256)
    if issuers[0] == issuers[1]:
        raise ValueError('distinct reviewers required')
    if type(submissions) is not tuple or len(submissions) != 2:
        raise ValueError('two gate submissions required')
    rows, keys = [], []
    for role, issuer, expected_pin, submission in zip(ROLES, issuers, pins, submissions, strict=True):
        if type(submission) is not tuple or len(submission) != 3:
            raise ValueError('typed gate submission required')
        att, signature, evidence = submission
        if type(att) is not Attestation or (att.role, att.issuer, att.context, att.candidate_evidence_sha256) != (
                role, issuer, expected_context, expected_candidate_evidence_sha256):
            raise ValueError('gate scope mismatch')
        body = att.canonical()
        match(body, expected_pin)
        match(bounded(evidence, MAX_EVIDENCE), att.evidence_sha256)
        key = key_for_reviewer(role, issuer)
        if type(signature) is not bytes or len(signature) != 32 or not hmac.compare_digest(signature, sign(att, key)):
            raise ValueError('gate authentication failed')
        keys.append(key)
        rows.append(dict(role=role, issuer=issuer, attestation_sha256=expected_pin,
                         evidence_sha256=att.evidence_sha256, signature_sha256=digest(signature),
                         fixture_verdict=att.verdict))
    if hmac.compare_digest(*keys):
        raise ValueError('distinct reviewer keys required')
    disposition = 'FIXTURE_CLEAR' if all(r['fixture_verdict'] == 'FIXTURE_CLEAR' for r in rows) else 'REVIEW_REQUIRED'
    return rows, disposition
