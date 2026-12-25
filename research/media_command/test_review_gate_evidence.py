from dataclasses import replace
import json
import unittest
from unittest.mock import Mock

from narration_binding import canonical, digest
from review_gate_evidence import Attestation, sign, verify_gates, MAX_EVIDENCE
import test_narration_binding as fixture_module


class GateTests(unittest.TestCase):
    def setUp(self):
        fixture = fixture_module.BindingTests('test_exact_binding_and_callback')
        fixture.setUp()
        # MC-012A output shape, built from the real bridge fixture; not a mux test.
        binding = fixture.check()
        b = json.loads(binding)
        self.binding = canonical(dict(schema='mc-narrated-candidate-v1',
            witnessed_package_sha256=b['witnessed_sha256'], candidate_id=b['candidate_id'],
            binding_sha256=digest(binding), plan_sha256=digest(b'fixture plan'),
            narration_manifest_sha256=b['narration_sha256'], artifact_sha256=b['artifact_sha256'],
            captions_sha256=b['captions_sha256'], pcm_sha256=b['pcm_sha256'],
            caption_origin='SCRIPTED_SYNTHETIC_NOT_ASR', publication='HOLD', privacy='PENDING', rights='UNVERIFIED'))
        self.pin = digest(self.binding)
        self.keys = (bytes(range(32)), bytes(reversed(range(32))))
        self.issuers = ('privacy-fixture', 'rights-fixture')
        self.submissions = tuple(self.make(role, issuer, key) for role, issuer, key in
                                 zip(('privacy', 'rights'), self.issuers, self.keys, strict=True))
        self.pins = tuple(digest(a.canonical()) for a, _, _ in self.submissions)
        self.resolver = Mock(side_effect=lambda role, issuer: self.keys[self.issuers.index(issuer)])

    def make(self, role, issuer, key, verdict='FIXTURE_CLEAR'):
        evidence = ('synthetic evidence for '+role).encode()
        a = Attestation(role, issuer, 'batch-001', self.pin, digest(evidence), verdict)
        return a, sign(a, key), evidence

    def check(self, submissions=None, **kw):
        args = dict(candidate_evidence=self.binding, submissions=self.submissions if submissions is None else submissions,
                    expected_candidate_evidence_sha256=self.pin, expected_context='batch-001',
                    expected_issuers=self.issuers, expected_attestation_sha256=self.pins,
                    key_for_reviewer=self.resolver)
        return verify_gates(**(args | kw))

    def test_exact_clear_still_hold(self):
        result = json.loads(self.check())
        self.assertEqual(result['fixture_disposition'], 'FIXTURE_CLEAR')
        self.assertEqual((result['publication'], result['privacy'], result['rights']), ('HOLD', 'PENDING', 'UNVERIFIED'))
        self.assertEqual(result['artifact_sha256'], json.loads(self.binding)['artifact_sha256'])
        self.assertEqual([r['attestation_sha256'] for r in result['checks']], list(self.pins))
        self.assertEqual(self.resolver.call_count, 2)
        self.assertEqual(self.check(), canonical(result))

    def test_blocked_and_inconclusive_require_review(self):
        for verdict in ('BLOCKED', 'INCONCLUSIVE'):
            sub = (self.submissions[0], self.make('rights', self.issuers[1], self.keys[1], verdict))
            pins = tuple(digest(a.canonical()) for a, _, _ in sub)
            with self.subTest(verdict=verdict):
                self.assertEqual(json.loads(self.check(sub, expected_attestation_sha256=pins))['fixture_disposition'], 'REVIEW_REQUIRED')

    def test_wrong_binding_context_and_role_before_key(self):
        for kw in (dict(expected_candidate_evidence_sha256='0'*64), dict(expected_context='batch-002'),
                   dict(submissions=self.submissions[::-1]), dict(expected_issuers=self.issuers[::-1]),
                   dict(expected_issuers=(self.issuers[0],)*2)):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                self.check(**kw)
        self.resolver.assert_not_called()

    def test_rehashed_approval_cannot_bypass_hold(self):
        for field, value in (('publication','OPEN'), ('privacy','PASS'), ('rights','VERIFIED')):
            bad = canonical(json.loads(self.binding) | {field:value})
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.check(candidate_evidence=bad, expected_candidate_evidence_sha256=digest(bad))
        self.resolver.assert_not_called()

    def test_wrong_derivative_schema_or_missing_plan_refused(self):
        for change in (dict(schema='mc-narration-binding-v1'), dict(plan_sha256=None), dict(caption_origin='ASR')):
            bad = canonical(json.loads(self.binding) | change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.check(candidate_evidence=bad, expected_candidate_evidence_sha256=digest(bad))
        self.resolver.assert_not_called()

    def test_correctly_signed_alternate_requires_new_pin(self):
        a, _, evidence = self.submissions[0]
        changed = replace(a, verdict='BLOCKED')
        with self.assertRaisesRegex(ValueError, 'digest mismatch'):
            self.check(((changed, sign(changed, self.keys[0]), evidence), self.submissions[1]))
        self.resolver.assert_not_called()

    def test_tampered_evidence_and_signature(self):
        a, sig, evidence = self.submissions[0]
        for sub in ((a, sig, b'altered'), (a, sig, b'x'*(MAX_EVIDENCE+1)),
                    (a, b'x'*32, evidence), (a, bytearray(sig), evidence)):
            with self.subTest(sub=sub[0].role), self.assertRaises(ValueError):
                self.check((sub,self.submissions[1]))

    def test_wrong_or_reused_key(self):
        with self.assertRaisesRegex(ValueError, 'authentication'):
            self.check(key_for_reviewer=lambda *_: b'x'*32)
        reused = (self.submissions[0], self.make('rights', self.issuers[1], self.keys[0]))
        with self.assertRaisesRegex(ValueError, 'distinct reviewer keys'):
            self.check(reused, key_for_reviewer=lambda *_: self.keys[0])

    def test_invalid_verdict_and_missing_submission(self):
        for verdict in ('PASS', 'APPROVED', 'OPEN', True):
            with self.subTest(verdict=verdict), self.assertRaises(ValueError):
                self.make('privacy', self.issuers[0], self.keys[0], verdict)
        with self.assertRaises(ValueError):
            self.check(self.submissions[:1])
