import json
import unittest
from unittest.mock import Mock

from narration_binding import canonical, digest, GATES
from narrated_redaction import verify_narrated_redaction
from privacy_pixels import Mask, WIDTH, HEIGHT, FRAMES
from redacted_review import verify_redacted_reviews
from review_gate_evidence import Attestation, sign


class RedactedReviewTests(unittest.TestCase):
    def setUp(self):
        self.original, self.derivative = b'original fixture mux', b'redacted fixture mux'
        self.captions = b'WEBVTT\n\nfixture'
        self.pcm = digest(b'fixture PCM')
        mask = Mask(8, 10, 16, 12)
        before, after = [], []
        for scale, value, fill in ((1, 70, 16), (2, 90, 128), (2, 180, 128)):
            w, h = WIDTH//scale, HEIGHT//scale
            before.append(bytes([value])*(w*h))
            after.append(bytes(fill if 8//scale <= x < 24//scale and 10//scale <= y < 22//scale else value
                               for y in range(h) for x in range(w)))
        before, after = b''.join(before)*FRAMES, b''.join(after)*FRAMES
        self.parent = canonical(dict(schema='mc-narrated-candidate-v1', candidate_id=digest(before),
            artifact_sha256=digest(self.original), captions_sha256=digest(self.captions), pcm_sha256=self.pcm,
            witnessed_package_sha256=digest(b'witness'), binding_sha256=digest(b'binding'),
            plan_sha256=digest(b'plan'), narration_manifest_sha256=digest(b'narration'),
            caption_origin='SCRIPTED_SYNTHETIC_NOT_ASR', **GATES))
        self.parent_pin = digest(self.parent)
        self.redaction = verify_narrated_redaction(self.parent, self.original, self.derivative, self.captions, mask,
            expected_candidate_sha256=self.parent_pin, expected_mask_sha256=digest(mask.body(self.parent_pin)),
            expected_derivative_sha256=digest(self.derivative),
            decode_mux=lambda media: (before if media == self.original else after, self.pcm))
        self.redaction_pin = digest(self.redaction)
        self.keys = (bytes(range(32)), bytes(reversed(range(32))))
        self.issuers = ('privacy-fixture', 'rights-fixture')
        self.submissions = self.make_submissions(self.redaction_pin)
        self.resolver = Mock(side_effect=lambda role, issuer: self.keys[self.issuers.index(issuer)])

    def make_submissions(self, target, verdict='FIXTURE_CLEAR'):
        rows = []
        for role, issuer, key in zip(('privacy', 'rights'), self.issuers, self.keys, strict=True):
            evidence = ('fixture '+role).encode()
            att = Attestation(role, issuer, 'redacted-001', target, digest(evidence), verdict)
            rows.append((att, sign(att, key), evidence))
        return tuple(rows)

    def check(self, **kw):
        args = dict(parent=self.parent, redaction=self.redaction, derivative=self.derivative, captions=self.captions,
                    submissions=self.submissions, expected_parent_sha256=self.parent_pin,
                    expected_redaction_sha256=self.redaction_pin, expected_context='redacted-001',
                    expected_issuers=self.issuers,
                    expected_attestation_sha256=tuple(digest(a.canonical()) for a, _, _ in self.submissions),
                    key_for_reviewer=self.resolver)
        return json.loads(verify_redacted_reviews(**(args | kw)))

    def test_exact_derivative_fresh_attestations_still_hold(self):
        result = self.check()
        self.assertEqual(result['candidate_id'], json.loads(self.redaction)['derivative_candidate_id'])
        self.assertEqual(result['artifact_sha256'], digest(self.derivative))
        self.assertEqual(result['fixture_disposition'], 'FIXTURE_CLEAR')
        self.assertEqual(result['editorial'], 'FRESH_REVIEW_REQUIRED')
        self.assertEqual({k:result[k] for k in GATES}, GATES)
        self.assertEqual(result['coverage_check'], 'NOT_CHECKED')
        self.assertEqual(self.resolver.call_count, 2)

    def test_original_signed_reviews_cannot_transfer(self):
        old = self.make_submissions(self.parent_pin)
        with self.assertRaisesRegex(ValueError, 'scope mismatch'):
            self.check(submissions=old, expected_attestation_sha256=tuple(digest(a.canonical()) for a, _, _ in old))
        self.resolver.assert_not_called()

    def test_wrong_bytes_or_pins_before_key_lookup(self):
        for change in (dict(derivative=self.original), dict(captions=b'wrong'), dict(parent=self.parent+b' '),
                       dict(expected_redaction_sha256='0'*64), dict(expected_parent_sha256='0'*64)):
            with self.subTest(change=change.keys()), self.assertRaises(ValueError):
                self.check(**change)
        self.resolver.assert_not_called()

    def test_rehashed_lineage_and_scope_mutations(self):
        for field, value in (('original_candidate_id','0'*64), ('candidate_evidence_sha256','0'*64),
                             ('derivative_candidate_id',json.loads(self.parent)['candidate_id']),
                             ('pcm_sha256','0'*64), ('metadata_check','PASS'), ('coverage_check','PASS'),
                             ('editorial','APPROVED'), ('visual_check','NOT_CHECKED'), ('publication','OPEN')):
            bad = canonical(json.loads(self.redaction) | {field:value})
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.check(redaction=bad, expected_redaction_sha256=digest(bad))
        self.resolver.assert_not_called()

    def test_blocked_reviews_remain_pending(self):
        sub = self.make_submissions(self.redaction_pin, 'BLOCKED')
        result = self.check(submissions=sub, expected_attestation_sha256=tuple(digest(a.canonical()) for a, _, _ in sub))
        self.assertEqual(result['fixture_disposition'], 'REVIEW_REQUIRED')
        self.assertEqual(result['publication'], 'HOLD')

    def test_tampered_signature_rejected(self):
        att, _, evidence = self.submissions[0]
        with self.assertRaisesRegex(ValueError, 'authentication'):
            self.check(submissions=((att,b'x'*32,evidence), self.submissions[1]))
