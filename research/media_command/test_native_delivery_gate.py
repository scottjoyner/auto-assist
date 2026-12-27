import json
import unittest
from unittest.mock import patch

import native_delivery_gate as gate
from narration_binding import digest
from review_gate_evidence import Attestation, sign
import media_av_delivery as av
import media_review_decisions as core
import media_delivery_decisions as ledger
import media_delivery_snapshot as delivery
import test_media_delivery_snapshot as fixtures


class NativeGateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixtures.IntegrationTests.setUpClass()
        cls.addClassCleanup(fixtures.IntegrationTests.doClassCleanups)
        f=fixtures.IntegrationTests
        cls.raw,cls.media,cls.path=f.raw,f.media,f.path
        cls.params=dict(f.pins,expected_snapshot_sha256=digest(f.raw),
                        expected_head=f.current.head,expected_candidate=f.candidate)
        cls.scope=gate.scope(cls.raw,*cls.media,**cls.params)
        cls.keys=(b'p'*32,b'r'*32)
        cls.issuers=('fixture-privacy','fixture-rights')

    def inputs(self,verdicts=('FIXTURE_CLEAR','FIXTURE_CLEAR'),scope=None):
        scope=self.scope if scope is None else scope
        submissions=[]
        for role,issuer,key,verdict in zip(('privacy','rights'),self.issuers,self.keys,verdicts,strict=True):
            doc=('Synthetic '+role+' evidence; not clearance.').encode()
            a=Attestation(role,issuer,'native-fixture',digest(scope),digest(doc),verdict)
            submissions.append((a,sign(a,key),doc))
        return tuple(submissions)

    def verify(self,submissions=None,**changes):
        rows=self.inputs() if submissions is None else submissions
        args=dict(self.params,expected_scope_sha256=digest(self.scope),
            expected_context='native-fixture',expected_issuers=self.issuers,
            expected_attestation_sha256=tuple(digest(a.canonical()) for a,_,_ in rows),
            key_for_reviewer=lambda role,issuer:self.keys[('privacy','rights').index(role)])
        args.update(changes)
        return json.loads(gate.verify(self.raw,*self.media,rows,**args))

    def test_actual_media_and_authenticated_hold(self):
        before=self.path.read_bytes()
        original=av.run
        def guard(tool,args):
            if 'libx264' in args or 'aac' in args: raise AssertionError('unexpected encoding')
            return original(tool,args)
        with patch.object(av,'run',side_effect=guard): result=self.verify()
        self.assertEqual(result['fixture_disposition'],'FIXTURE_CLEAR')
        self.assertEqual(result['scope']['editorial_decision'],'NEEDS_CHANGES')
        self.assertEqual((result['publication'],result['privacy'],result['rights'],result['human_approved']),
                         ('HOLD','PENDING','UNVERIFIED',False))
        self.assertEqual(before,self.path.read_bytes())

    def test_blocked_role_never_clears(self):
        result=self.verify(self.inputs(('FIXTURE_CLEAR','BLOCKED')))
        self.assertEqual(result['fixture_disposition'],'REVIEW_REQUIRED')

    def test_wrong_candidate_and_stale_head(self):
        with self.assertRaisesRegex(ValueError,'candidate scope'): self.verify(expected_candidate='0'*64)
        with self.assertRaises(ValueError): self.verify(expected_head=fixtures.IntegrationTests.initial.head)
        with self.assertRaises(ValueError): self.verify(expected_snapshot_sha256='0'*64)

    def test_role_scope_and_evidence_tamper(self):
        a,b=self.inputs()
        with self.assertRaises(ValueError): self.verify((b,a))
        with self.assertRaises(ValueError): self.verify((a,(b[0],b[1],b[2]+b'x')))
        with self.assertRaises(ValueError): self.verify((a,(b[0],bytes(32),b[2])))

    def test_external_pins_and_policy(self):
        with self.assertRaises(ValueError): self.verify(expected_scope_sha256='0'*64)
        with self.assertRaises(ValueError): self.verify(expected_context='other')
        with self.assertRaises(ValueError): self.verify(expected_issuers=(self.issuers[0],)*2)
        with self.assertRaises(ValueError): self.verify(expected_attestation_sha256=('0'*64,)*2)

    def test_no_cross_revision_reuse(self):
        f=fixtures.IntegrationTests
        state=ledger.append(self.path,*self.media,expected_head=f.current.head,
            candidate=f.candidate,reviewer='synthetic',decision='REJECT',note='Fixture revision',**f.pins)
        raw=delivery.capture(self.path,*self.media,expected_head=state.head,**f.pins)
        args=dict(self.params,expected_snapshot_sha256=digest(raw),expected_head=state.head)
        new_scope=gate.scope(raw,*self.media,**args)
        self.assertNotEqual(new_scope,self.scope)
        rows=self.inputs()
        with self.assertRaisesRegex(ValueError,'scope mismatch'):
            gate.verify(raw,*self.media,rows,**args,expected_scope_sha256=digest(new_scope),
                expected_context='native-fixture',expected_issuers=self.issuers,
                expected_attestation_sha256=tuple(digest(a.canonical()) for a,_,_ in rows),
                key_for_reviewer=lambda role,issuer:self.keys[('privacy','rights').index(role)])
