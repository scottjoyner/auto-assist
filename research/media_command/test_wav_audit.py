import hashlib
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from authenticated_completion import AuthenticatedStore
from custody_reference import Custody
from wav_fixture import Plan, admit, audit_wav, run_fixture
from worker_receipt import Receipt, tag

KEY = bytes(range(32))
PLAN = Plan(struct.pack('<8h', -32768, -3, -1, 0, 1, 3, 32766, 32767))


class WavAuditTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'fixture.sqlite'
        self.store = AuthenticatedStore.create(self.path, 100)
        self.addCleanup(self.store.close)
        self.store.claim_worker(0, PLAN.job, 120, 'worker-a')

    def commit(self, payload=None):
        if payload is None:
            payload = PLAN.expected()
        r = Receipt('worker-a', PLAN.job, 0, hashlib.sha256(payload).hexdigest(), len(payload))
        sig = tag(r, KEY)
        self.assertEqual(self.store.complete_worker(r, sig, payload=payload,
                         key_for_worker=lambda _: KEY, sample_tick=lambda: 110), 'COMMITTED')
        return Custody(r, sig, payload)

    def audit(self, store=None, plan=PLAN, worker='worker-a', epoch=0, key=KEY):
        return audit_wav(store or self.store, plan, worker=worker, epoch=epoch,
                         key_for_worker=lambda _: key)

    def test_real_worker_reopen_restart_and_audit_without_execution(self):
        r, sig, payload = run_fixture(PLAN, 'worker-a', 0, KEY)
        self.assertEqual(admit(self.store, PLAN, r, sig, payload, key_for_worker=lambda _: KEY,
                              sample_tick=lambda: 110), 'COMMITTED')
        self.store.close()
        peer = AuthenticatedStore(self.path)
        self.addCleanup(peer.close)
        peer.restart(0)
        before = peer.state()
        with patch('wav_fixture.execute', side_effect=AssertionError('unexpected execution')):
            self.assertEqual(self.audit(peer), Custody(r, sig, payload))
        self.assertEqual(peer.state(), before)
        self.assertEqual(peer.db.execute('SELECT publication FROM completion').fetchone(), ('HOLD',))
        self.assertEqual(peer.db.execute('SELECT count(*) FROM artifact_custody').fetchone(), (1,))

    def test_valid_signature_wrong_samples_rejected(self):
        expected = PLAN.expected()
        wrong = expected[:-1] + bytes([expected[-1] ^ 1])
        stored = self.commit(wrong)
        self.assertEqual(self.store.audit_worker(PLAN.job, key_for_worker=lambda _: KEY), stored)
        with self.assertRaisesRegex(ValueError, 'WAV oracle'):
            self.audit()

    def test_valid_signature_wrong_header_rejected(self):
        wrong = bytearray(PLAN.expected())
        struct.pack_into('<I', wrong, 24, 16000)
        self.commit(bytes(wrong))
        with self.assertRaisesRegex(ValueError, 'WAV oracle'):
            self.audit()

    def test_wrong_source_and_assignment_rejected(self):
        self.commit()
        with self.assertRaisesRegex(RuntimeError, 'incomplete custody'):
            self.audit(plan=Plan(b'\x00\x00'))
        for kwargs in ({'worker': 'worker-b'}, {'epoch': 1}, {'epoch': False}):
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(ValueError, 'assignment'):
                self.audit(**kwargs)

    def test_missing_custody_and_corrupt_payload(self):
        with self.assertRaisesRegex(RuntimeError, 'incomplete custody'):
            self.audit()
        self.commit()
        self.store.db.execute("UPDATE artifact_custody SET payload=X'00'")
        with self.assertRaisesRegex(ValueError, 'authentication'):
            self.audit()
        self.store.db.execute('DELETE FROM artifact_custody')
        with self.assertRaisesRegex(RuntimeError, 'incomplete custody'):
            self.audit()

    def test_wrong_key_and_untyped_plan(self):
        self.commit()
        with self.assertRaisesRegex(ValueError, 'authentication'):
            self.audit(key=b'x' * 32)
        with self.assertRaisesRegex(ValueError, 'typed plan'):
            self.audit(plan=PLAN.pcm)

    def test_maximum_input_historical_audit(self):
        plan = Plan(b'\xff\x7f' * 2048)
        self.store.claim_worker(0, plan.job, 120, 'worker-a')
        r, sig, payload = run_fixture(plan, 'worker-a', 0, KEY)
        self.assertEqual(admit(self.store, plan, r, sig, payload, key_for_worker=lambda _: KEY,
                              sample_tick=lambda: 110), 'COMMITTED')
        self.assertEqual(len(payload), 4140)
        self.assertEqual(self.audit(plan=plan), Custody(r, sig, payload))
