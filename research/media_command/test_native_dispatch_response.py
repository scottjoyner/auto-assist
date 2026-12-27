import json
import unittest
from unittest.mock import patch

import native_dispatch_response as bridge
import native_delivery_gate as gate
import media_delivery_review_dispatch as dispatch
import media_delivery_decisions as ledger
import media_delivery_snapshot as delivery
import media_av_delivery as av
from narration_binding import canonical, digest
from review_gate_evidence import Attestation, sign
import test_media_delivery_snapshot as fixtures


class ResponseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixtures.IntegrationTests.setUpClass()
        cls.addClassCleanup(fixtures.IntegrationTests.doClassCleanups)
        f=fixtures.IntegrationTests
        cls.raw,cls.media,cls.path=f.raw,f.media,f.path
        cls.pins=dict(f.pins,expected_snapshot_sha256=digest(f.raw),
                      expected_head=f.current.head,expected_candidate=f.candidate)
        cls.request=dispatch.create(*cls.media,**f.pins)
        cls.pins['expected_request_sha256']=digest(cls.request)
        cls.scope=bridge.scope(cls.request,cls.raw,*cls.media,**cls.pins)
        cls.keys=(b'p'*32,b'r'*32)
        cls.issuers=('fixture-privacy','fixture-rights')

    def rows(self,raw=None,verdicts=('FIXTURE_CLEAR','FIXTURE_CLEAR')):
        raw=self.scope if raw is None else raw
        result=[]
        for role,issuer,key,verdict in zip(('privacy','rights'),self.issuers,self.keys,verdicts,strict=True):
            doc=('Fixture '+role+' only; not clearance.').encode()
            a=Attestation(role,issuer,'dispatch-fixture',digest(raw),digest(doc),verdict)
            result.append((a,sign(a,key),doc))
        return tuple(result)

    def check(self,rows=None,request=None,snapshot=None,**changes):
        rows=self.rows() if rows is None else rows
        args=dict(self.pins,expected_scope_sha256=digest(self.scope),
            expected_context='dispatch-fixture',expected_issuers=self.issuers,
            expected_attestation_sha256=tuple(digest(a.canonical()) for a,_,_ in rows),
            key_for_reviewer=lambda role,issuer:self.keys[('privacy','rights').index(role)])
        args.update(changes)
        return json.loads(bridge.verify(self.request if request is None else request,
            self.raw if snapshot is None else snapshot,*self.media,rows,**args))

    def test_actual_dispatch_snapshot_and_delivery_inventory(self):
        before=self.path.read_bytes()
        original=av.run
        def guard(tool,args):
            if 'libx264' in args or 'aac' in args: raise AssertionError('unexpected encoding')
            return original(tool,args)
        with patch.object(av,'run',side_effect=guard):
            result=self.check()
        model=result['scope']
        self.assertEqual(model['dispatch_sha256'],digest(self.request))
        self.assertEqual([r['task_sha256'] for r in result['checks']],
                         [r['task_sha256'] for r in json.loads(self.request)['tasks']])
        self.assertEqual(model['inventory_scope'],'DELIVERY_ONLY')
        self.assertEqual([a['role'] for a in model['assets']],
            ['lossless-master','delivery-video','delivery-captions','delivery-manifest'])
        self.assertEqual(model['source_rights_census'],'NOT_CHECKED')
        self.assertEqual(model['metadata_scan'],'NOT_CHECKED')
        self.assertEqual((result['publication'],result['privacy'],result['rights'],result['human_approved']),
                         ('HOLD','PENDING','UNVERIFIED',False))
        self.assertEqual(model['review_scope']['editorial_decision'],'NEEDS_CHANGES')
        self.assertEqual(before,self.path.read_bytes())

    def test_blocked_role_preserved(self):
        self.assertEqual(self.check(self.rows(verdicts=('FIXTURE_CLEAR','BLOCKED')))['fixture_disposition'],
                         'REVIEW_REQUIRED')

    def test_wrong_request_pin_preflight(self):
        with patch.object(gate,'scope',side_effect=AssertionError('unexpected media audit')):
            with self.assertRaises(ValueError): self.check(expected_request_sha256='0'*64)

    def test_rehashed_task_checklist_refused(self):
        obj=json.loads(self.request)
        task=obj['tasks'][0]; task['checks'].pop(); task.pop('task_sha256')
        task['task_sha256']=digest(canonical(task))
        raw=canonical(obj)
        with self.assertRaisesRegex(ValueError,'dispatch mismatch'):
            self.check(request=raw,expected_request_sha256=digest(raw))

    def test_snapshot_only_attestation_and_wrong_role_refused(self):
        raw=canonical(json.loads(self.scope)['review_scope'])
        with self.assertRaisesRegex(ValueError,'scope mismatch'):
            self.check(self.rows(raw))
        a,b=self.rows()
        with self.assertRaises(ValueError): self.check((b,a))

    def test_revision_refuses_previous_responses(self):
        f=fixtures.IntegrationTests
        state=ledger.append(self.path,*self.media,expected_head=f.current.head,
            candidate=f.candidate,reviewer='synthetic',decision='REJECT',
            note='Fixture revision',**f.pins)
        raw=delivery.capture(self.path,*self.media,expected_head=state.head,**f.pins)
        params=dict(self.pins,expected_snapshot_sha256=digest(raw),expected_head=state.head)
        new=bridge.scope(self.request,raw,*self.media,**params)
        self.assertNotEqual(new,self.scope)
        with self.assertRaisesRegex(ValueError,'scope mismatch'):
            self.check(snapshot=raw,expected_snapshot_sha256=digest(raw),
                       expected_head=state.head,expected_scope_sha256=digest(new))
