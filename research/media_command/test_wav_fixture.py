from dataclasses import replace
import hashlib
import io
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch
import wave

from authenticated_completion import AuthenticatedStore
from restart_reference import StaleEpoch
from subprocess_reference import Outcome, Receipt as ProcessReceipt
from wav_fixture import Plan, admit, run_fixture
from worker_receipt import tag

KEY = bytes(range(32))  # public synthetic fixture, never a production credential


class WavTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'fixture.sqlite'
        self.store = AuthenticatedStore.create(self.path, 100)
        self.addCleanup(self.store.close)
        self.plan = Plan(struct.pack('<8h', -32768, -3, -1, 0, 1, 3, 32766, 32767))
        self.store.claim_worker(0, self.plan.job, 120, 'worker-a')

    def run_worker(self):
        return run_fixture(self.plan, 'worker-a', 0, KEY)

    def finish(self, result, *, plan=None, store=None, tick=lambda: 110):
        return admit(store or self.store, plan or self.plan, *result,
                     key_for_worker=lambda _: KEY, sample_tick=tick)

    def count(self):
        return self.store.db.execute('SELECT count(*) FROM completion').fetchone()[0]

    def test_real_subprocess_and_wav_decode(self):
        r, sig, data = self.run_worker()
        with wave.open(io.BytesIO(data), 'rb') as w:
            self.assertEqual((w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()), (1, 2, 8000, 8))
            self.assertEqual(struct.unpack('<8h', w.readframes(8)), (-16384, -2, -1, 0, 0, 1, 16383, 16383))
        self.assertEqual(self.finish((r, sig, data)), 'COMMITTED')
        self.assertEqual(self.store.db.execute('SELECT sha256,size,publication FROM completion').fetchone(), (r.digest, len(data), 'HOLD'))

    def test_deterministic_replay_after_reopen(self):
        result = self.run_worker()
        self.assertEqual(self.finish(result), 'COMMITTED')
        self.assertEqual(self.run_worker(), result)
        peer = AuthenticatedStore(self.path)
        self.addCleanup(peer.close)
        peer.restart(0)
        self.assertEqual(self.finish(result, store=peer, tick=lambda: self.fail()), 'EXACT_REPLAY')
        self.assertEqual(self.count(), 1)

    def test_valid_tag_wrong_audio_refused(self):
        r, _, data = self.run_worker()
        wrong = data[:-1] + bytes([data[-1] ^ 1])
        forged = replace(r, digest=hashlib.sha256(wrong).hexdigest())
        with self.assertRaisesRegex(ValueError, 'oracle'):
            self.finish((forged, tag(forged, KEY), wrong))
        self.assertEqual(self.count(), 0)

    def test_wrong_plan_refused(self):
        with self.assertRaisesRegex(ValueError, 'plan binding'):
            self.finish(self.run_worker(), plan=Plan(b'\x01\x00'))
        self.assertEqual(self.count(), 0)

    def test_bad_tag_refused(self):
        r, _, data = self.run_worker()
        with self.assertRaisesRegex(ValueError, 'verification'):
            self.finish((r, b'x' * 32, data))
        self.assertEqual(self.count(), 0)

    def test_expiry_refuses_valid_output(self):
        with self.assertRaisesRegex(RuntimeError, 'expired'):
            self.finish(self.run_worker(), tick=lambda: 120)
        self.assertEqual(self.count(), 0)

    def test_restart_refuses_valid_output(self):
        result = self.run_worker()
        self.store.restart(0)
        with self.assertRaises(StaleEpoch):
            self.finish(result)
        self.assertEqual(self.count(), 0)

    def test_non_success_worker_never_admitted(self):
        for outcome in (Outcome.TIMEOUT, Outcome.OUTPUT_LIMIT, Outcome.EXIT_ERROR, Outcome.SPAWN_ERROR):
            with patch('wav_fixture.execute', return_value=ProcessReceipt(outcome, 1, b'', b'')):
                with self.assertRaisesRegex(RuntimeError, 'execution failed'):
                    self.run_worker()
        self.assertEqual(self.count(), 0)

    def test_input_bounds_and_identity(self):
        for pcm in (b'', b'1', b'x'*4098, bytearray(b'12')):
            with self.assertRaises(ValueError):
                Plan(pcm)
        self.assertNotEqual(Plan(b'12').job, Plan(b'13').job)
        self.assertEqual(Plan(b'12').job, Plan(b'12').job)

    def test_max_input_real_process(self):
        plan = Plan(b'\xff\x7f' * 2048)
        self.store.claim_worker(0, plan.job, 120, 'worker-a')
        result = run_fixture(plan, 'worker-a', 0, KEY)
        self.assertEqual(len(result[2]), 4140)
        self.assertEqual(self.finish(result, plan=plan), 'COMMITTED')
