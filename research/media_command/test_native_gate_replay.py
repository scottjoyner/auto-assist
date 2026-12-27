import json
import unittest
from unittest.mock import Mock

from narration_binding import canonical, digest, GATES
from review_gate_evidence import Attestation, sign
from native_gate_replay import replay


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.issuers = ('fixture-privacy', 'fixture-rights')
        self.keys = (b'p'*32, b'r'*32)
        self.scope = canonical(dict(schema='mc-native-delivery-gate-scope-v1',
            **{field: digest(field.encode()) for field in (
                'candidate_id', 'master_sha256', 'parent_manifest_sha256',
                'delivery_manifest_sha256', 'package_sha256', 'snapshot_sha256',
                'review_head_sha256')}, review_sequence=1,
            editorial_decision='NEEDS_CHANGES', **GATES))
        self.fixture()

    def fixture(self, verdicts=('FIXTURE_CLEAR', 'FIXTURE_CLEAR')):
        rows, submissions = [], []
        for role, issuer, key, verdict in zip(('privacy', 'rights'), self.issuers,
                                               self.keys, verdicts, strict=True):
            doc = ('Synthetic '+role).encode()
            att = Attestation(role, issuer, 'offline-fixture', digest(self.scope), digest(doc), verdict)
            sig = sign(att, key)
            submissions.append((att, sig, doc))
            rows.append(dict(role=role, issuer=issuer, attestation_sha256=digest(att.canonical()),
                evidence_sha256=digest(doc), signature_sha256=digest(sig), fixture_verdict=verdict))
        self.submissions = tuple(submissions)
        self.evidence = canonical(dict(schema='mc-native-delivery-gate-evidence-v1',
            scope=json.loads(self.scope), scope_sha256=digest(self.scope), context='offline-fixture',
            checks=rows, fixture_disposition=('FIXTURE_CLEAR' if verdicts == ('FIXTURE_CLEAR',)*2
            else 'REVIEW_REQUIRED'), human_approved=False, **GATES))
        self.lookup = Mock(side_effect=lambda role, issuer: self.keys[('privacy','rights').index(role)])
        self.params = dict(expected_scope_sha256=digest(self.scope),
            expected_evidence_sha256=digest(self.evidence), expected_context='offline-fixture',
            expected_issuers=self.issuers, expected_attestation_sha256=tuple(r['attestation_sha256'] for r in rows),
            key_for_reviewer=self.lookup)

    def check(self, scope=None, evidence=None, submissions=None, **kw):
        return replay(self.scope if scope is None else scope, self.evidence if evidence is None else evidence,
            self.submissions if submissions is None else submissions, **(self.params | kw))

    def test_exact_replay(self):
        self.assertEqual(self.check(), self.evidence)
        self.assertEqual(self.lookup.call_count, 2)
        self.assertEqual({k: json.loads(self.evidence)[k] for k in GATES}, GATES)

    def test_blocked_and_inconclusive(self):
        for verdict in ('BLOCKED', 'INCONCLUSIVE'):
            self.fixture(('FIXTURE_CLEAR', verdict))
            self.assertEqual(json.loads(self.check())['fixture_disposition'], 'REVIEW_REQUIRED')

    def test_stale_scope_or_wrong_record_pin_before_keys(self):
        for kw in (dict(expected_scope_sha256='0'*64), dict(expected_evidence_sha256='0'*64)):
            with self.assertRaises(ValueError): self.check(**kw)
        self.lookup.assert_not_called()

    def test_rehashed_record_mutation(self):
        for change in (dict(human_approved=True), dict(publication='OPEN'), dict(checks=[]),
                       dict(context='other'), dict(fixture_disposition='REVIEW_REQUIRED'), dict(extra=1)):
            raw = canonical(json.loads(self.evidence) | change)
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, 'replay mismatch'):
                self.check(evidence=raw, expected_evidence_sha256=digest(raw))

    def test_signature_document_and_role_substitution(self):
        a,b = self.submissions
        for rows in ((b,a), (a,(b[0],bytes(32),b[2])), (a,(b[0],b[1],b[2]+b'x'))):
            with self.assertRaises(ValueError): self.check(submissions=rows)

    def test_new_revision_cannot_reuse_old_attestations(self):
        changed = canonical(json.loads(self.scope) | dict(review_sequence=2, review_head_sha256=digest(b'next')))
        with self.assertRaisesRegex(ValueError,'scope mismatch'):
            self.check(scope=changed, expected_scope_sha256=digest(changed))

    def test_duplicate_reviewer_policy_and_shared_key(self):
        with self.assertRaises(ValueError): self.check(expected_issuers=(self.issuers[0],)*2)
        a,b = self.submissions
        rows = (a,(b[0],sign(b[0],self.keys[0]),b[2]))
        with self.assertRaisesRegex(ValueError,'distinct reviewer keys'):
            self.check(submissions=rows, key_for_reviewer=lambda *_: self.keys[0])

    def test_noncanonical_and_gate_scope_before_keys(self):
        for raw in (self.scope+b' ', canonical(json.loads(self.scope)|dict(publication='OPEN'))):
            with self.assertRaises(ValueError): self.check(scope=raw, expected_scope_sha256=digest(raw))
        self.lookup.assert_not_called()

    def test_bounds_before_keys(self):
        for field in ('scope','evidence'):
            with self.assertRaises(ValueError): self.check(**{field:b'x'*32769})
        self.lookup.assert_not_called()
