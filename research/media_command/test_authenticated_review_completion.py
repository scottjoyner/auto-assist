import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from authenticated_review_completion import complete_verified_review
from metadata_policy import verify_metadata
from narration_binding import canonical, digest, GATES
from review_gate_evidence import Attestation, sign
from review_round_journal import Journal
from rights_inventory import Inventory, sign as sign_inventory, verify_inventory
from unified_review import review_target


class CompletionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/'rounds.db'
        self.j = Journal(self.path)
        self.addCleanup(self.j.close)
        self.context, self.issuer = 'review-001', 'inventory-fixture'
        self.issuers, self.keys = ('privacy-fixture', 'rights-fixture'), (b'p'*32, b'r'*32)
        self.resolver = Mock(side_effect=lambda role, issuer: self.keys[self.issuers.index(issuer)])
        self.derivative, self.captions = b'fixture derivative', b'WEBVTT\n\nfixture'
        original, candidate, pcm, source = map(digest, (b'original', b'pixels', b'pcm', b'source'))
        preview, witness, narration = map(digest, (b'preview', b'witness', b'narration'))
        self.catalog = canonical(dict(schema='mc-preview-batch-v1', publication='HOLD',
            candidates=[dict(candidate_id=candidate, representative=source, source_aliases=[source],
                             artifact_sha256=preview, **GATES)],
            sources=[dict(source_sha256=source, decoded_sha256=candidate, artifact_sha256=preview)]))
        self.binding = canonical(dict(schema='mc-narration-binding-v1', witnessed_sha256=witness,
            candidate_id=candidate, artifact_sha256=original, captions_sha256=digest(self.captions),
            pcm_sha256=pcm, narration_sha256=narration, caption_origin='SCRIPTED_SYNTHETIC_NOT_ASR',
            catalog_sha256=digest(self.catalog), representative=source, preview_sha256=preview, **GATES))
        segments = (digest(b'first'), digest(b'second'))
        self.plan = canonical(dict(schema='mc-narration-plan-v1', sample_rate=22050, samples=44100, pcm_sha256=pcm,
            cues=[dict(start_ms=i*1000, end_ms=i*1000+100, text=text, segment_sha256=segments[i])
                  for i,text in enumerate(('Hello.', 'Goodbye.'))]))
        self.parent = canonical(dict(schema='mc-narrated-candidate-v1', candidate_id=candidate,
            artifact_sha256=original, captions_sha256=digest(self.captions), pcm_sha256=pcm,
            witnessed_package_sha256=witness, binding_sha256=digest(self.binding), plan_sha256=digest(self.plan),
            narration_manifest_sha256=narration, caption_origin='SCRIPTED_SYNTHETIC_NOT_ASR', **GATES))
        self.redaction = canonical(dict(schema='mc-narrated-redaction-v1', candidate_evidence_sha256=digest(self.parent),
            original_candidate_id=candidate, derivative_candidate_id=digest(b'changed pixels'),
            derivative_sha256=digest(self.derivative), captions_sha256=digest(self.captions), pcm_sha256=pcm,
            visual_evidence_sha256=digest(b'visual'), mask_sha256=digest(b'mask'), visual_check='FIXTURE_EXACT',
            audio_check='FIXTURE_EXACT', metadata_check='NOT_CHECKED', coverage_check='NOT_CHECKED',
            editorial='FRESH_REVIEW_REQUIRED', **GATES))
        self.assets = tuple(sorted([('video-source',source),('narration-plan',digest(self.plan)),
                                   ('speech-segment-1',segments[0]),('speech-segment-2',segments[1])]))
        self.docs = tuple((role+' '+pin).encode() for role,pin in self.assets)
        probe = canonical(dict(format=dict(format_name='mov,mp4,m4a,3gp,3g2,mj2',nb_streams=2),
            streams=[dict(index=i,codec_type=t,codec_name=c,disposition=dict(default=1,attached_pic=0))
                     for i,(t,c) in enumerate((('video','h264'),('audio','alac')))],
            chapters=[],programs=[],stream_groups=[]))
        self.metadata = verify_metadata(self.redaction,self.derivative,
            expected_redaction_sha256=digest(self.redaction),probe=lambda _:probe)
        self.configure(self.inventory())
        self.j.register(self.context,self.target)

    def inventory(self, status='FIXTURE_DOCUMENTED'):
        inv = Inventory(self.issuer,self.context,digest(self.redaction),
            tuple((role,asset,digest(doc),status) for (role,asset),doc in zip(self.assets,self.docs,strict=True)))
        key = b'i'*32
        return verify_inventory(self.parent,self.binding,self.catalog,self.plan,self.redaction,inv,
            sign_inventory(inv,key),self.docs,expected_parent_sha256=digest(self.parent),
            expected_redaction_sha256=digest(self.redaction),expected_inventory_sha256=digest(inv.canonical()),
            expected_issuer=self.issuer,expected_context=self.context,key_for_issuer=lambda _:key)

    def configure(self, rights):
        self.inputs = dict(parent=self.parent,redaction=self.redaction,derivative=self.derivative,
                           captions=self.captions,rights_evidence=rights,metadata_evidence=self.metadata)
        self.policy = dict(expected_parent_sha256=digest(self.parent),expected_redaction_sha256=digest(self.redaction),
                           expected_rights_sha256=digest(rights),expected_metadata_sha256=digest(self.metadata),
                           expected_rights_issuer=self.issuer,expected_context=self.context)
        self.target = digest(review_target(**self.inputs,**self.policy))

    def submissions(self, verdict='FIXTURE_CLEAR', target=None):
        rows = []
        for role,issuer,key in zip(('privacy','rights'),self.issuers,self.keys,strict=True):
            evidence = role.encode()
            att = Attestation(role,issuer,self.context,target or self.target,digest(evidence),verdict)
            rows.append((att,sign(att,key),evidence))
        return tuple(rows)

    def complete(self, sub=None, **changes):
        sub = self.submissions() if sub is None else sub
        args = self.inputs|self.policy|dict(submissions=sub,expected_target_sha256=self.target,
            expected_issuers=self.issuers,expected_attestation_sha256=tuple(digest(a.canonical()) for a,_,_ in sub),
            key_for_reviewer=self.resolver)
        return complete_verified_review(self.j,**(args|changes))

    def pending(self):
        self.assertEqual(self.j.db.execute('SELECT receipt_pin,receipt FROM rounds WHERE context=?',
                                          (self.context,)).fetchone(),(None,None))

    def test_authenticated_commit_and_retry_reauthenticate(self):
        result = self.complete()
        self.assertEqual(result.status,'COMMITTED')
        self.assertEqual(result.receipt_sha256,digest(result.receipt))
        self.assertEqual(self.j.read(self.context,expected_receipt_sha256=result.receipt_sha256),result.receipt)
        obj = json.loads(result.receipt)
        self.assertEqual(len(obj['checks']),2)
        self.assertEqual({k:obj[k] for k in GATES},GATES)
        again = self.complete()
        self.assertEqual((again.status,again.receipt),('ALREADY_COMMITTED',result.receipt))
        self.assertEqual(self.resolver.call_count,4)

    def test_second_bad_signature_never_consumes_round(self):
        first,(att,_,evidence) = self.submissions()
        with self.assertRaisesRegex(ValueError,'authentication'):
            self.complete((first,(att,b'x'*32,evidence)))
        self.pending()
        self.assertEqual(self.complete().status,'COMMITTED')

    def test_substitution_and_wrong_policy_never_consume(self):
        for change in (dict(derivative=b'other'),dict(captions=b'other'),dict(rights_evidence=b'other'),
                       dict(metadata_evidence=b'other'),dict(expected_target_sha256='0'*64)):
            with self.subTest(change=change),self.assertRaises(ValueError):
                self.complete(**change)
            self.pending()
        self.resolver.assert_not_called()

    def test_prior_signatures_never_consume(self):
        with self.assertRaisesRegex(ValueError,'scope mismatch'):
            self.complete(self.submissions(target=digest(self.redaction)))
        self.pending()

    def test_conflicting_authenticated_receipt_does_not_replace(self):
        first = self.complete()
        with self.assertRaisesRegex(ValueError,'already completed'):
            self.complete(self.submissions('BLOCKED'))
        self.assertEqual(self.j.read(self.context,expected_receipt_sha256=first.receipt_sha256),first.receipt)

    def test_unregistered_new_target_rejected_even_authenticated(self):
        self.configure(self.inventory('BLOCKED'))
        with self.assertRaisesRegex(ValueError,'target mismatch'):
            self.complete()
        self.pending()

    def test_blocked_inventory_receipt_keeps_all_gates(self):
        self.context = 'review-002'
        self.configure(self.inventory('BLOCKED'))
        self.j.register(self.context,self.target)
        result = self.complete()
        obj = json.loads(result.receipt)
        self.assertEqual(obj['fixture_disposition'],'REVIEW_REQUIRED')
        self.assertEqual({k:obj[k] for k in GATES},GATES)
        self.assertEqual(result.status,'COMMITTED')
