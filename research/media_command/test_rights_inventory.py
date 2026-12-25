from dataclasses import replace
import json
import unittest
from unittest.mock import Mock

from narration_binding import canonical, digest, GATES
from narrated_redaction import verify_narrated_redaction
from privacy_pixels import Mask, WIDTH, HEIGHT, FRAMES
from rights_inventory import Inventory, required_assets, sign, verify_inventory, MAX_DOCUMENT
import test_narration_binding as fixture_module


class RightsTests(unittest.TestCase):
    def setUp(self):
        f = fixture_module.BindingTests('test_exact_binding_and_callback')
        f.setUp()
        mask = Mask(8, 10, 16, 12)
        before, after = [], []
        for scale, value, fill in ((1,70,16),(2,90,128),(2,180,128)):
            w,h = WIDTH//scale,HEIGHT//scale
            before.append(bytes([value])*(w*h))
            after.append(bytes(fill if 8//scale <= x < 24//scale and 10//scale <= y < 22//scale else value
                               for y in range(h) for x in range(w)))
        before, after = b''.join(before)*FRAMES,b''.join(after)*FRAMES
        f.candidate = digest(before)
        self.aliases = sorted([f.source,digest(b'metadata-only remux alias')])
        f.source = self.aliases[0]
        f.batch['sources'] = [dict(source_sha256=source, artifact_sha256=digest(f.preview),
                                   decoded_sha256=f.candidate, artifact_bytes=len(f.preview),
                                   thumbnail_sha256=f.thumb) for source in self.aliases]
        f.batch['candidates'][0].update(candidate_id=f.candidate, representative=f.source, source_aliases=self.aliases)
        self.segments = (b'\x01\x00'*2205,b'\x02\x00'*2205)
        f.pcm = digest(b''.join(s.ljust(44100,b'\0') for s in self.segments))
        f.narration['pcm_sha256'] = f.pcm
        f.verifier.return_value = f.pcm
        f.refresh()
        self.binding = f.check()
        self.catalog = f.catalog
        self.plan = canonical(dict(schema='mc-narration-plan-v1', sample_rate=22050, samples=44100,
            pcm_sha256=f.pcm, cues=[dict(start_ms=i*1000,end_ms=i*1000+100,text=text,
            segment_sha256=digest(s)) for i,(text,s) in enumerate(zip(('Hello.','Goodbye.'),self.segments,strict=True))]))
        self.parent = canonical(dict(schema='mc-narrated-candidate-v1', witnessed_package_sha256=digest(f.witness),
            candidate_id=f.candidate, binding_sha256=digest(self.binding), plan_sha256=digest(self.plan),
            narration_manifest_sha256=digest(f.manifest), artifact_sha256=digest(f.artifact),
            captions_sha256=digest(f.captions), pcm_sha256=f.pcm, caption_origin='SCRIPTED_SYNTHETIC_NOT_ASR', **GATES))
        self.parent_pin = digest(self.parent)
        derivative = b'synthetic redacted mux'
        self.redaction = verify_narrated_redaction(self.parent,f.artifact,derivative,f.captions,mask,
            expected_candidate_sha256=self.parent_pin, expected_mask_sha256=digest(mask.body(self.parent_pin)),
            expected_derivative_sha256=digest(derivative),
            decode_mux=lambda media:(before if media==f.artifact else after,f.pcm))
        self.redaction_pin = digest(self.redaction)
        # Expected census independently constructed from fixture inputs, not required_assets().
        self.required = tuple(sorted([('video-source',s) for s in self.aliases]+[
            ('narration-plan',digest(self.plan)),('speech-segment-1',digest(self.segments[0])),
            ('speech-segment-2',digest(self.segments[1]))]))
        self.documents = tuple(f'original synthetic fixture declaration: {role} {asset}'.encode() for role,asset in self.required)
        self.inventory = Inventory('fixture-rights-issuer','batch-001',self.redaction_pin,
            tuple((role,asset,digest(doc),'FIXTURE_DOCUMENTED') for (role,asset),doc in zip(self.required,self.documents,strict=True)))
        self.key = bytes(range(32))
        self.resolver = Mock(return_value=self.key)
        self.sig = sign(self.inventory,self.key)
        self.inventory_pin = digest(self.inventory.canonical())

    def check(self, **kw):
        args = dict(parent=self.parent,binding=self.binding,catalog=self.catalog,plan=self.plan,redaction=self.redaction,
            inventory=self.inventory,signature=self.sig,documents=self.documents,expected_parent_sha256=self.parent_pin,
            expected_redaction_sha256=self.redaction_pin,expected_inventory_sha256=self.inventory_pin,
            expected_issuer='fixture-rights-issuer',expected_context='batch-001',key_for_issuer=self.resolver)
        return json.loads(verify_inventory(**(args|kw)))

    def signed(self, inventory):
        return dict(inventory=inventory,signature=sign(inventory,self.key),expected_inventory_sha256=digest(inventory.canonical()))

    def test_exact_alias_and_speech_census_still_hold(self):
        observed = required_assets(self.parent,self.binding,self.catalog,self.plan,self.redaction,
            expected_parent_sha256=self.parent_pin,expected_redaction_sha256=self.redaction_pin)
        self.assertEqual(observed,self.required)
        result=self.check()
        self.assertEqual(tuple((r['role'],r['asset_sha256']) for r in result['assets']),self.required)
        self.assertEqual(result['fixture_disposition'],'FIXTURE_DOCUMENTED')
        self.assertEqual({k:result[k] for k in GATES},GATES)
        self.resolver.assert_called_once_with('fixture-rights-issuer')
        self.assertEqual(result,self.check(inventory=replace(self.inventory,assets=self.inventory.assets[::-1])))

    def test_missing_alias_or_speech_or_extra_asset_refused_even_signed(self):
        for i in range(len(self.required)):
            changed=replace(self.inventory,assets=self.inventory.assets[:i]+self.inventory.assets[i+1:])
            with self.subTest(asset=self.required[i]),self.assertRaisesRegex(ValueError,'asset census'):
                self.check(**self.signed(changed))
        extra=replace(self.inventory,assets=self.inventory.assets+(('video-source','0'*64,'0'*64,'FIXTURE_DOCUMENTED'),))
        with self.assertRaisesRegex(ValueError,'asset census'):
            self.check(**self.signed(extra))
        self.resolver.assert_not_called()

    def test_same_count_asset_substitution_refused_even_signed(self):
        role,_,doc,status=self.inventory.assets[-1]
        changed=replace(self.inventory,assets=self.inventory.assets[:-1]+((role,'0'*64,doc,status),))
        with self.assertRaisesRegex(ValueError,'asset census'):
            self.check(**self.signed(changed))
        self.resolver.assert_not_called()

    def test_duplicate_or_wrong_role_refused(self):
        row=self.inventory.assets[0]
        for assets in (self.inventory.assets+(row,), (('music',*row[1:]),)+self.inventory.assets[1:],
                       ((row[0],row[1],row[2],'APPROVED'),)+self.inventory.assets[1:]):
            with self.subTest(assets=assets),self.assertRaises(ValueError):
                sign(replace(self.inventory,assets=assets),self.key)

    def test_wrong_prior_pins_or_chain_before_key(self):
        for kw in (dict(expected_parent_sha256='0'*64),dict(expected_redaction_sha256='0'*64),
                   dict(binding=self.binding+b' '),dict(catalog=self.catalog+b' '),dict(plan=self.plan+b' '),
                   dict(expected_inventory_sha256='0'*64),dict(expected_context='other'),dict(expected_issuer='other')):
            with self.subTest(kw=kw.keys()),self.assertRaises(ValueError):
                self.check(**kw)
        self.resolver.assert_not_called()

    def test_parent_inventory_cannot_transfer_to_derivative(self):
        changed=replace(self.inventory,derivative_evidence_sha256=self.parent_pin)
        with self.assertRaisesRegex(ValueError,'scope mismatch'):
            self.check(**self.signed(changed))
        self.resolver.assert_not_called()

    def test_document_tamper_missing_and_bounds_before_key(self):
        for documents in (self.documents[:-1], self.documents[::-1],(b'x',)+self.documents[1:],
                          (b'x'*(MAX_DOCUMENT+1),)+self.documents[1:]):
            with self.subTest(size=len(documents)),self.assertRaises(ValueError):
                self.check(documents=documents)
        self.resolver.assert_not_called()

    def test_valid_alternate_inventory_requires_retained_pin(self):
        role,asset,doc,_=self.inventory.assets[0]
        changed=replace(self.inventory,assets=((role,asset,doc,'BLOCKED'),)+self.inventory.assets[1:])
        with self.assertRaisesRegex(ValueError,'digest mismatch'):
            self.check(inventory=changed,signature=sign(changed,self.key))
        self.resolver.assert_not_called()

    def test_blocked_and_inconclusive_documents_require_review(self):
        role,asset,doc,_=self.inventory.assets[0]
        for status in ('BLOCKED','INCONCLUSIVE'):
            changed=replace(self.inventory,assets=((role,asset,doc,status),)+self.inventory.assets[1:])
            result=self.check(**self.signed(changed))
            self.assertEqual(result['fixture_disposition'],'REVIEW_REQUIRED')
            self.assertEqual(result['rights'],'UNVERIFIED')

    def test_wrong_key_and_signature_refused(self):
        for kw in (dict(key_for_issuer=lambda _:b'x'*32),dict(signature=b'x'*32),dict(signature=bytearray(self.sig))):
            with self.subTest(kw=kw.keys()),self.assertRaisesRegex(ValueError,'authentication'):
                self.check(**kw)

    def test_rehashed_redaction_scope_cannot_change(self):
        for field,value in (('publication','OPEN'),('rights','VERIFIED'),('original_candidate_id','0'*64),
                            ('pcm_sha256','0'*64),('derivative_candidate_id',json.loads(self.parent)['candidate_id']),
                            ('editorial','APPROVED'),('metadata_check','PASS'),('coverage_check','PASS')):
            bad=canonical(json.loads(self.redaction)|{field:value})
            changed=replace(self.inventory,derivative_evidence_sha256=digest(bad))
            with self.subTest(field=field),self.assertRaises(ValueError):
                self.check(redaction=bad,expected_redaction_sha256=digest(bad),**self.signed(changed))
        self.resolver.assert_not_called()
