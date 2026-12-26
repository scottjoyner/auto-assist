import json
import unittest
from dataclasses import replace
from unittest.mock import Mock

from metadata_policy import verify_metadata
from narration_binding import canonical, digest, GATES
from narrated_redaction import verify_narrated_redaction
from privacy_pixels import Mask, WIDTH, HEIGHT, FRAMES
from review_gate_evidence import Attestation, sign
from rights_inventory import Inventory, sign as sign_inventory, verify_inventory
from test_metadata_policy import report
from unified_review import review_target, verify_unified_reviews


class UnifiedTests(unittest.TestCase):
    def setUp(self):
        self.context = 'round-001'
        self.issuer = 'inventory-fixture'
        self.issuers = ('privacy-fixture', 'rights-fixture')
        self.keys = (b'p'*32, b'r'*32)
        self.inventory_key = b'i'*32
        self.resolver = Mock(side_effect=lambda role, issuer: self.keys[self.issuers.index(issuer)])
        self.derivative, self.original, self.captions = b'new fixture mux', b'old fixture mux', b'WEBVTT\n\nHello.'
        mask = Mask(8, 10, 16, 12)
        before, after = [], []
        for scale, value, fill in ((1,70,16),(2,90,128),(2,180,128)):
            w,h = WIDTH//scale, HEIGHT//scale
            before.append(bytes([value])*(w*h))
            after.append(bytes(fill if 8//scale <= x < 24//scale and 10//scale <= y < 22//scale else value
                               for y in range(h) for x in range(w)))
        before, after = b''.join(before)*FRAMES, b''.join(after)*FRAMES
        candidate, pcm = digest(before), digest(b'fixture PCM')
        aliases = sorted([digest(b'source one'), digest(b'source two')])
        preview, witness, narration = (digest(x) for x in (b'preview', b'witness', b'narration'))
        self.catalog = canonical(dict(schema='mc-preview-batch-v1', publication='HOLD',
            candidates=[dict(candidate_id=candidate, representative=aliases[0], source_aliases=aliases,
                             artifact_sha256=preview, **GATES)],
            sources=[dict(source_sha256=a, decoded_sha256=candidate, artifact_sha256=preview) for a in aliases]))
        self.binding = canonical(dict(schema='mc-narration-binding-v1', witnessed_sha256=witness,
            candidate_id=candidate, artifact_sha256=digest(self.original), captions_sha256=digest(self.captions),
            pcm_sha256=pcm, narration_sha256=narration, caption_origin='SCRIPTED_SYNTHETIC_NOT_ASR',
            catalog_sha256=digest(self.catalog), representative=aliases[0], preview_sha256=preview, **GATES))
        segments = (digest(b'speech one'), digest(b'speech two'))
        self.plan = canonical(dict(schema='mc-narration-plan-v1', sample_rate=22050, samples=44100, pcm_sha256=pcm,
            cues=[dict(start_ms=i*1000, end_ms=i*1000+100, text=text, segment_sha256=segments[i])
                  for i,text in enumerate(('Hello.','Goodbye.'))]))
        self.parent = canonical(dict(schema='mc-narrated-candidate-v1', candidate_id=candidate,
            artifact_sha256=digest(self.original), captions_sha256=digest(self.captions), pcm_sha256=pcm,
            witnessed_package_sha256=witness, binding_sha256=digest(self.binding), plan_sha256=digest(self.plan),
            narration_manifest_sha256=narration, caption_origin='SCRIPTED_SYNTHETIC_NOT_ASR', **GATES))
        self.parent_pin = digest(self.parent)
        self.redaction = verify_narrated_redaction(self.parent,self.original,self.derivative,self.captions,mask,
            expected_candidate_sha256=self.parent_pin, expected_mask_sha256=digest(mask.body(self.parent_pin)),
            expected_derivative_sha256=digest(self.derivative),
            decode_mux=lambda media:(before if media == self.original else after,pcm))
        self.redaction_pin = digest(self.redaction)
        required = tuple(sorted([('video-source',a) for a in aliases]+[('narration-plan',digest(self.plan)),
                          ('speech-segment-1',segments[0]),('speech-segment-2',segments[1])]))
        self.docs = tuple(('synthetic declaration '+role+' '+asset).encode() for role,asset in required)
        self.inventory = Inventory(self.issuer,self.context,self.redaction_pin,
            tuple((role,asset,digest(doc),'FIXTURE_DOCUMENTED') for (role,asset),doc in zip(required,self.docs,strict=True)))
        self.rights = self.issue_inventory(self.inventory)
        self.metadata = verify_metadata(self.redaction,self.derivative,
            expected_redaction_sha256=self.redaction_pin,probe=lambda _:canonical(report()))
        self.policy = dict(expected_parent_sha256=self.parent_pin, expected_redaction_sha256=self.redaction_pin,
            expected_rights_sha256=digest(self.rights),expected_metadata_sha256=digest(self.metadata),
            expected_rights_issuer=self.issuer,expected_context=self.context)
        self.inputs = dict(parent=self.parent,redaction=self.redaction,derivative=self.derivative,captions=self.captions,
            rights_evidence=self.rights,metadata_evidence=self.metadata)
        self.target = review_target(**self.inputs,**self.policy)
        self.target_pin = digest(self.target)
        self.submissions = self.sign_reviews(self.target_pin)

    def issue_inventory(self, inv):
        return verify_inventory(self.parent,self.binding,self.catalog,self.plan,self.redaction,inv,
            sign_inventory(inv,self.inventory_key),self.docs,expected_parent_sha256=self.parent_pin,
            expected_redaction_sha256=self.redaction_pin,expected_inventory_sha256=digest(inv.canonical()),
            expected_issuer=self.issuer,expected_context=self.context,key_for_issuer=lambda _:self.inventory_key)

    def sign_reviews(self, target, verdicts=('FIXTURE_CLEAR','FIXTURE_CLEAR'), context=None):
        rows = []
        for role,issuer,key,verdict in zip(('privacy','rights'),self.issuers,self.keys,verdicts,strict=True):
            evidence = ('fixture reviewer '+role).encode()
            att = Attestation(role,issuer,context or self.context,target,digest(evidence),verdict)
            rows.append((att,sign(att,key),evidence))
        return tuple(rows)

    def verify(self, submissions=None, **kw):
        sub = self.submissions if submissions is None else submissions
        args = self.inputs | self.policy | dict(submissions=sub,expected_target_sha256=self.target_pin,
            expected_issuers=self.issuers,expected_attestation_sha256=tuple(digest(a.canonical()) for a,_,_ in sub),
            key_for_reviewer=self.resolver)
        return json.loads(verify_unified_reviews(**(args|kw)))

    def test_verified_upstream_chain_and_two_signatures_still_hold(self):
        target = json.loads(self.target)
        for name,data in (('parent',self.parent),('redaction',self.redaction),('rights',self.rights),('metadata',self.metadata)):
            self.assertEqual(target[name+'_evidence_sha256'],digest(data))
        result = self.verify()
        self.assertEqual(result['target_sha256'],self.target_pin)
        self.assertEqual(result['artifact_sha256'],digest(self.derivative))
        self.assertEqual(result['fixture_disposition'],'FIXTURE_CLEAR')
        self.assertEqual({k:result[k] for k in GATES},GATES)
        self.assertEqual(result['coverage_check'],'NOT_CHECKED')
        self.assertEqual(self.resolver.call_count,2)
        self.assertEqual(self.target,review_target(**self.inputs,**self.policy))

    def test_no_prior_signature_transfer(self):
        for pin in (self.parent_pin,self.redaction_pin,digest(self.rights),digest(self.metadata)):
            with self.subTest(pin=pin),self.assertRaisesRegex(ValueError,'scope mismatch'):
                self.verify(self.sign_reviews(pin))
        self.resolver.assert_not_called()

    def test_bytes_and_pins_checked_before_reviewer_keys(self):
        for kw in (dict(parent=self.parent+b' '),dict(redaction=self.redaction+b' '),dict(derivative=self.original),
                   dict(captions=b'wrong'),dict(rights_evidence=b''),dict(metadata_evidence=b''),
                   dict(rights_evidence=self.rights+b' '),dict(metadata_evidence=self.metadata+b' '),
                   dict(expected_target_sha256='0'*64),dict(expected_rights_sha256='0'*64),
                   dict(expected_metadata_sha256='0'*64),dict(expected_context='round-002'),
                   dict(expected_rights_issuer='other')):
            with self.subTest(kw=kw.keys()),self.assertRaises(ValueError): self.verify(**kw)
        self.resolver.assert_not_called()

    def test_rehashed_cross_derivative_and_gate_mutations_refused(self):
        for name,raw,changes in (
            ('rights',self.rights,dict(parent_evidence_sha256='0'*64,redaction_evidence_sha256='0'*64,
                                     issuer='other',context='other',publication='OPEN',fixture_disposition='REVIEW_REQUIRED')),
            ('metadata',self.metadata,dict(redaction_evidence_sha256='0'*64,candidate_id='0'*64,
                  artifact_sha256='0'*64,policy='other',metadata_check='PASS',coverage_check='PASS',privacy='PASS'))):
            for field,value in changes.items():
                bad = canonical(json.loads(raw)|{field:value})
                kw = {name+'_evidence':bad,'expected_'+name+'_sha256':digest(bad)}
                with self.subTest(name=name,field=field),self.assertRaises(ValueError): self.verify(**kw)
        self.resolver.assert_not_called()

    def test_blocked_and_inconclusive_inventory_cannot_be_overridden(self):
        for status in ('BLOCKED','INCONCLUSIVE'):
            assets = self.inventory.assets
            inv = replace(self.inventory,assets=((*assets[0][:3],status),)+assets[1:])
            rights = self.issue_inventory(inv)
            inputs = self.inputs|dict(rights_evidence=rights)
            policy = self.policy|dict(expected_rights_sha256=digest(rights))
            target = digest(review_target(**inputs,**policy))
            with self.subTest(status=status):
                result = self.verify(self.sign_reviews(target),rights_evidence=rights,
                    expected_rights_sha256=digest(rights),expected_target_sha256=target)
                self.assertEqual(result['fixture_disposition'],'REVIEW_REQUIRED')
                self.assertEqual(result['publication'],'HOLD')

    def test_changed_valid_metadata_invalidates_old_reviews(self):
        changed = report()
        del changed['format']['tags']['encoder']
        metadata = verify_metadata(self.redaction,self.derivative,expected_redaction_sha256=self.redaction_pin,
                                   probe=lambda _:canonical(changed))
        pin = digest(metadata)
        target = digest(review_target(**(self.inputs|dict(metadata_evidence=metadata)),
                                    **(self.policy|dict(expected_metadata_sha256=pin))))
        self.assertNotEqual(target,self.target_pin)
        with self.assertRaisesRegex(ValueError,'scope mismatch'):
            self.verify(metadata_evidence=metadata,expected_metadata_sha256=pin,expected_target_sha256=target)
        self.resolver.assert_not_called()

    def test_review_verdicts_context_and_signature(self):
        for verdict in ('BLOCKED','INCONCLUSIVE'):
            self.assertEqual(self.verify(self.sign_reviews(self.target_pin,('FIXTURE_CLEAR',verdict)))['fixture_disposition'],
                             'REVIEW_REQUIRED')
        with self.assertRaisesRegex(ValueError,'scope mismatch'):
            self.verify(self.sign_reviews(self.target_pin,context='round-002'))
        att,_,evidence = self.submissions[0]
        with self.assertRaisesRegex(ValueError,'authentication'):
            self.verify(((att,b'x'*32,evidence),self.submissions[1]))

    def test_rehashed_rights_census_and_status_mismatch(self):
        obj = json.loads(self.rights)
        assets = obj['assets']
        for rows in (assets[:-2],assets+[assets[0]],assets[::-1],
                     [assets[0]|dict(asset_sha256='0'*64)]+assets[1:],
                     [assets[0]|dict(fixture_status='BLOCKED')]+assets[1:]):
            bad = canonical(obj|dict(assets=rows))
            with self.subTest(rows=len(rows)),self.assertRaises(ValueError):
                review_target(**(self.inputs|dict(rights_evidence=bad)),**(self.policy|dict(expected_rights_sha256=digest(bad))))
