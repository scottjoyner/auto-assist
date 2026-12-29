import json
from pathlib import Path
import tempfile
import unittest
from dataclasses import replace
from unittest.mock import patch
import check_custody_review_response as f
import media_custody_review_export as e
import media_custody_review_journal as j
import media_native_assembly as n
import media_custody_review_response as r
import review_admission_handoff as h
from worker_receipt import Receipt,tag

KEY=b'w'*32
WORKER='fixture-review-auditor'

class AdmissionTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.args,self.tasks,self.registry,self.responses=f.fixture()
        self.key=lambda *k:self.registry.get(k)
        p=self.root/'review.db'
        j.initialize(p,self.args,f.PINS,self.key)
        self.old,self.old_head=e.capture(p,self.args,f.PINS,self.key)
        for item in self.responses: j.submit(p,self.args,f.PINS,self.key,item)
        self.data,self.head=e.capture(p,self.args,f.PINS,self.key)
        self.policy=h.Policy(n.digest(self.data),self.head)
        self.store=h.ReviewAdmissionStore.create(self.root/'coordinator.db',100)
        self.addCleanup(self.close)
    def close(self):
        self.store.close()
    def claim(self,data=None,policy=None):
        return self.store.claim_review(self.data if data is None else data,self.args,f.PINS,self.key,
            policy=self.policy if policy is None else policy,epoch=0,expiry=120,worker=WORKER)
    def receipt(self,payload):
        r=Receipt(WORKER,h.job(payload),0,n.digest(payload),len(payload))
        return r,tag(r,KEY)
    def finish(self,receipt,signature,**changes):
        kwargs=dict(policy=self.policy,worker=WORKER,epoch=0,key_for_worker=lambda _:KEY,sample_tick=lambda:110)
        kwargs.update(changes)
        return self.store.complete_review(self.data,self.args,f.PINS,self.key,receipt,signature,**kwargs)
    def test_real_rows_completion_restart_replay(self):
        payload=self.claim(); receipt,signature=self.receipt(payload)
        with patch.object(r,'respond',side_effect=AssertionError('new signing forbidden')):
            self.assertEqual(self.finish(receipt,signature),'COMMITTED')
            self.store.restart(0)
            state=self.store.state()
            self.store.close()
            self.store=h.ReviewAdmissionStore(self.root/'coordinator.db')
            self.assertEqual(self.finish(receipt,signature,sample_tick=lambda:self.fail('replay sampled clock')),'EXACT_REPLAY')
            stored=self.store.audit_review(self.data,self.args,f.PINS,self.key,policy=self.policy,
                worker=WORKER,epoch=0,key_for_worker=lambda _:KEY)
        self.assertEqual(stored.payload,payload)
        self.assertEqual(self.store.state(),state)
        self.assertEqual(self.store.db.execute('SELECT publication FROM completion').fetchall(),[('HOLD',)])
    def test_stale_export_never_claims(self):
        with self.assertRaisesRegex(ValueError,'external head'):
            self.claim(self.old,h.Policy(n.digest(self.old),self.head))
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM lease').fetchone(),(0,))
    def test_wrong_worker_signature_and_policy(self):
        payload=self.claim(); receipt,signature=self.receipt(payload)
        with self.assertRaises(ValueError): self.finish(receipt,bytes(32))
        with self.assertRaises(ValueError): self.finish(receipt,signature,policy=h.Policy('0'*64,self.head))
        self.assertEqual(self.store.state(),(0,100))
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM completion').fetchone(),(0,))
    def test_expired_and_unassigned_refused(self):
        payload=h.descriptor(self.data,self.args,f.PINS,self.key,policy=self.policy)
        receipt,signature=self.receipt(payload)
        with self.assertRaises(ValueError): self.finish(receipt,signature)
        self.claim()
        with self.assertRaises(RuntimeError): self.finish(receipt,signature,sample_tick=lambda:120)
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM completion').fetchone(),(0,))
    def test_descriptor_tamper_and_direct_adapter_methods(self):
        payload=self.claim(); receipt,signature=self.receipt(payload)
        bad=replace(receipt,digest='0'*64)
        with self.assertRaises(ValueError): self.finish(bad,tag(bad,KEY))
        for call in (self.store.claim_worker,self.store.complete_worker):
            with self.assertRaises(RuntimeError): call()
