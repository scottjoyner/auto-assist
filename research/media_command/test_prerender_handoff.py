import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from dataclasses import replace

import prerender_handoff as h
import media_native_profile as n
from worker_receipt import Receipt,tag

KEY=b'r'*32
WORKER='fixture-native-cpu'

class RenderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp=tempfile.TemporaryDirectory(); cls.addClassCleanup(tmp.cleanup)
        cls.source=Path(tmp.name)/'source.raw'
        cls.source.write_bytes(bytes([96])*(1080*1920)+bytes([128])*(1080*1920//2))
        cls.plan=n.Plan('portrait-1080p',1,n.digest(cls.source.read_bytes()))
        cls.spec=h.intent(cls.plan,work_bytes=32*1024**2)
        cls.pin=n.digest(cls.spec)
        cls.art,cls.man=n.build(cls.source,cls.plan,work_bytes=32*1024**2)
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/'coordinator.db'
        self.store=h.RenderStore.create(self.path,100)
        self.addCleanup(lambda:self.store.close())
    def claim(self):
        self.store.claim_render(self.spec,expected_pin=self.pin,epoch=0,expiry=120,worker=WORKER)
    def receipt(self,art=None,man=None):
        payload=h.result(self.spec,self.art if art is None else art,self.man if man is None else man,expected_pin=self.pin)
        receipt=Receipt(WORKER,h.job(self.spec),0,n.digest(payload),len(payload))
        return receipt,tag(receipt,KEY)
    def finish(self,receipt,signature,**kw):
        args=dict(expected_pin=self.pin,worker=WORKER,epoch=0,key_for_worker=lambda _:KEY,sample_tick=lambda:110)
        args.update(kw)
        return self.store.complete_render(self.spec,self.source,self.art,self.man,receipt,signature,**args)
    def test_actual_claim_render_complete_restart(self):
        self.claim()
        art,man=self.store.render_claimed(self.spec,self.source,expected_pin=self.pin,worker=WORKER,epoch=0,now_tick=101)
        receipt,sig=self.receipt(art,man)
        self.assertEqual(self.store.complete_render(self.spec,self.source,art,man,receipt,sig,expected_pin=self.pin,
            worker=WORKER,epoch=0,key_for_worker=lambda _:KEY,sample_tick=lambda:110),'COMMITTED')
        self.store.restart(0); state=self.store.state()
        self.store.close(); self.store=h.RenderStore(self.path)
        with patch.object(n,'build',side_effect=AssertionError('reencode')):
            self.assertEqual(self.store.complete_render(self.spec,self.source,art,man,receipt,sig,expected_pin=self.pin,
                worker=WORKER,epoch=0,key_for_worker=lambda _:KEY,sample_tick=lambda:self.fail('clock sampled')),'EXACT_REPLAY')
            stored=self.store.audit_render(self.spec,self.source,art,man,expected_pin=self.pin,
                worker=WORKER,epoch=0,key_for_worker=lambda _:KEY)
        self.assertEqual(stored.receipt,receipt)
        self.assertEqual(self.store.state(),state)
        self.assertEqual(self.store.db.execute('SELECT publication FROM completion').fetchall(),[('HOLD',)])
    def test_policy_refusal_before_claim(self):
        with self.assertRaises(ValueError):
            self.store.claim_render(self.spec,expected_pin='0'*64,epoch=0,expiry=120,worker=WORKER)
        m=json.loads(self.spec);m['threads']=8;bad=n.canonical(m)
        with self.assertRaises(ValueError):
            self.store.claim_render(bad,expected_pin=n.digest(bad),epoch=0,expiry=120,worker=WORKER)
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM lease').fetchone(),(0,))
    def test_unassigned_or_expired_execution(self):
        with patch.object(n,'build',side_effect=AssertionError('unexpected renderer')):
            with self.assertRaises(RuntimeError): self.store.render_claimed(self.spec,self.source,expected_pin=self.pin,worker=WORKER,epoch=0,now_tick=101)
            self.claim()
            for worker,t in (('wrong',101),(WORKER,120)):
                with self.assertRaises(RuntimeError):
                    self.store.render_claimed(self.spec,self.source,expected_pin=self.pin,worker=worker,epoch=0,now_tick=t)
    def test_wrong_receipt_before_audit_and_expiry(self):
        self.claim();receipt,sig=self.receipt()
        with patch.object(n,'audit',side_effect=AssertionError('unexpected audit')):
            with self.assertRaises(ValueError): self.finish(receipt,bytes(32))
            wrong=replace(receipt,job='0'*64)
            with self.assertRaises(ValueError): self.finish(wrong,tag(wrong,KEY))
        with self.assertRaises(RuntimeError): self.finish(receipt,sig,sample_tick=lambda:120)
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM completion').fetchone(),(0,))
    def test_wrong_source_and_wrong_artifact(self):
        self.claim()
        bad=self.path.with_name('bad.raw');bad.write_bytes(bytes(self.plan.raw_bytes()))
        with self.assertRaisesRegex(ValueError,'digest'):
            self.store.render_claimed(self.spec,bad,expected_pin=self.pin,worker=WORKER,epoch=0,now_tick=101)
        with self.assertRaises(ValueError): h.result(self.spec,self.art+b'x',self.man,expected_pin=self.pin)
    def test_resource_hold_before_render(self):
        self.claim()
        with patch.object(h,'resource_guard',side_effect=RuntimeError('resource HOLD')),patch.object(n,'build',side_effect=AssertionError('unexpected renderer')):
            with self.assertRaisesRegex(RuntimeError,'resource HOLD'):
                self.store.render_claimed(self.spec,self.source,expected_pin=self.pin,worker=WORKER,epoch=0,now_tick=101)
