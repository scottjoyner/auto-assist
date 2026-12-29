import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch
import prerender_handoff as h
import prerender_reuse as reuse
import media_native_profile as n
from worker_receipt import Receipt,tag
from test_prerender_handoff import RenderTests,KEY,WORKER

class ReuseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        RenderTests.setUpClass()
        cls.addClassCleanup(RenderTests.doClassCleanups)
        f=RenderTests
        cls.source,cls.spec,cls.pin,cls.art,cls.man=f.source,f.spec,f.pin,f.art,f.man
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.prior=h.RenderStore.create(self.root/'prior.db',100)
        self.addCleanup(self.prior.close)
        self.store=reuse.ReuseRenderStore.create(self.root/'new.db',100)
        self.addCleanup(self.store.close)
        self.prior.claim_render(self.spec,expected_pin=self.pin,epoch=0,expiry=120,worker=WORKER)
        payload=h.result(self.spec,self.art,self.man,expected_pin=self.pin)
        receipt=Receipt(WORKER,h.job(self.spec),0,n.digest(payload),len(payload))
        self.prior.complete_render(self.spec,self.source,self.art,self.man,receipt,tag(receipt,KEY),
            expected_pin=self.pin,worker=WORKER,epoch=0,key_for_worker=lambda _:KEY,sample_tick=lambda:110)
        self.prior.restart(0)
        self.store.claim_render(self.spec,expected_pin=self.pin,epoch=0,expiry=120,worker=WORKER)
    def check(self,**changes):
        args=dict(expected_pin=self.pin,worker=WORKER,epoch=0,now_tick=101,prior_worker=WORKER,
            prior_epoch=0,key_for_prior_worker=lambda _:KEY,artifact_pin=n.digest(self.art),manifest_pin=n.digest(self.man))
        args.update(changes)
        return self.store.reuse_claimed(self.spec,self.source,self.art,self.man,self.prior,**args)
    def test_reuse_without_encoder_and_settle(self):
        before=(self.root/'prior.db').read_bytes()
        with patch.object(n,'build',side_effect=AssertionError('unexpected encode')):
            a,m=self.check()
            self.assertEqual((a,m),(self.art,self.man))
            payload=h.result(self.spec,a,m,expected_pin=self.pin)
            receipt=Receipt(WORKER,h.job(self.spec),0,n.digest(payload),len(payload))
            self.assertEqual(self.store.complete_render(self.spec,self.source,a,m,receipt,tag(receipt,KEY),
                expected_pin=self.pin,worker=WORKER,epoch=0,key_for_worker=lambda _:KEY,sample_tick=lambda:110),'COMMITTED')
        self.assertEqual((self.root/'prior.db').read_bytes(),before)
    def test_wrong_pins_before_audit(self):
        with patch.object(self.prior,'audit_render',side_effect=AssertionError('unexpected audit')):
            for k in ('artifact_pin','manifest_pin'):
                with self.assertRaises(ValueError):self.check(**{k:'0'*64})
    def test_invalid_lease_before_audit(self):
        with patch.object(self.prior,'audit_render',side_effect=AssertionError('unexpected audit')):
            with self.assertRaises(RuntimeError):self.check(now_tick=120)
            with self.assertRaises(RuntimeError):self.check(worker='wrong')
    def test_historical_authentication_required(self):
        with self.assertRaises(ValueError):self.check(key_for_prior_worker=lambda _:b'x'*32)
        with self.assertRaises(ValueError):self.check(prior_epoch=1)
    def test_modified_historical_custody_refused(self):
        self.prior.db.execute("UPDATE artifact_custody SET payload=?",(b'changed',))
        with self.assertRaises(ValueError):self.check()
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM completion').fetchone(),(0,))
