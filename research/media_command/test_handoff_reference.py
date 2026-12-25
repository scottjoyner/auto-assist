from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from authenticated_completion import AuthenticatedStore
from handoff_reference import Source, accept, digest, produce, verify_handoff
from restart_reference import StaleEpoch
from subprocess_reference import Outcome, Receipt as ExecutionReceipt
from worker_receipt import tag

KEY = bytes(range(32))
SOURCE = Source(2, 2, b"\x00\x01\xfe\xff")


class HandoffTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "fixture.sqlite"
        self.store = AuthenticatedStore.create(self.path, 100)
        self.addCleanup(self.store.close)
        self.store.claim_worker(0, SOURCE.job(), 120, "worker-a")

    def produce(self):
        return produce(SOURCE, "worker-a", 0, KEY)

    def accept(self, handoff, *, source=SOURCE, store=None, sample=lambda: 110):
        return accept(store or self.store, source, handoff, worker="worker-a", epoch=0,
                      key_for_worker=lambda _: KEY, sample_tick=sample)

    def count(self):
        return self.store.db.execute("SELECT count(*) FROM completion").fetchone()[0]

    def test_end_to_end_and_reopen(self):
        handoff = self.produce()
        self.assertEqual(handoff.artifact, b"P5\n2 2\n255\n\xff\xfe\x01\x00")
        self.assertEqual(self.accept(handoff), "COMMITTED")
        peer = AuthenticatedStore(self.path)
        self.addCleanup(peer.close)
        self.assertEqual(peer.db.execute("SELECT job,sha256,size,publication FROM completion").fetchone(),
                         (SOURCE.job(), digest(handoff.artifact), len(handoff.artifact), "HOLD"))
        self.assertEqual(peer.restart(0).expired, 0)
        self.assertEqual(self.accept(handoff, store=peer, sample=lambda: self.fail()), "EXACT_REPLAY")
        self.assertEqual(self.count(), 1)

    def test_deterministic_handoff(self):
        self.assertEqual(self.produce(), self.produce())

    def test_source_identity_includes_shape(self):
        self.assertNotEqual(SOURCE.job(), Source(1, 4, SOURCE.pixels).job())
        self.assertNotEqual(SOURCE.job(), Source(2, 2, b"abcd").job())

    def test_wrong_source(self):
        with self.assertRaises(ValueError):
            self.accept(self.produce(), source=Source(1, 4, SOURCE.pixels))
        self.assertEqual(self.count(), 0)

    def test_signed_wrong_transform(self):
        h = self.produce()
        wrong = SOURCE.pgm()
        receipt = replace(h.receipt, digest=digest(wrong), size=len(wrong))
        with self.assertRaisesRegex(ValueError, "recipe output"):
            self.accept(replace(h, artifact=wrong, receipt=receipt, signature=tag(receipt, KEY)))
        self.assertEqual(self.count(), 0)

    def test_bad_signature_and_source_hash(self):
        h = self.produce()
        for bad in (replace(h, signature=b"x" * 32), replace(h, source_sha256="a" * 64)):
            with self.assertRaises(ValueError):
                self.accept(bad)
        self.assertEqual(self.count(), 0)

    def test_wrong_worker_or_epoch(self):
        h = self.produce()
        for receipt in (replace(h.receipt, worker="worker-b"), replace(h.receipt, epoch=1)):
            with self.assertRaises(ValueError):
                self.accept(replace(h, receipt=receipt, signature=tag(receipt, KEY)))
        self.assertEqual(self.count(), 0)

    def test_restart_and_expiry(self):
        h = self.produce()
        with self.assertRaisesRegex(RuntimeError, "expired"):
            self.accept(h, sample=lambda: 120)
        self.store.restart(0)
        with self.assertRaises(StaleEpoch):
            self.accept(h)
        self.assertEqual(self.count(), 0)

    def test_worker_failure_does_not_sign(self):
        for outcome in (Outcome.TIMEOUT, Outcome.OUTPUT_LIMIT, Outcome.EXIT_ERROR, Outcome.SPAWN_ERROR):
            with patch("handoff_reference.execute", return_value=ExecutionReceipt(outcome, 1, b"", b"")):
                with self.assertRaisesRegex(RuntimeError, "execution failed"):
                    self.produce()
        self.assertEqual(self.count(), 0)

    def test_invalid_sources_and_maximum(self):
        for args in ((True, 1, b"a"), (0, 1, b""), (33, 33, b"x" * 1089), (1, 1, bytearray(b"a")), (1, 2, b"a")):
            with self.subTest(args=args), self.assertRaises(ValueError):
                Source(*args)
        source = Source(32, 32, bytes(range(256)) * 4)
        h = produce(source, "worker-a", 0, KEY)
        self.assertTrue(verify_handoff(source, h, worker="worker-a", epoch=0, key=KEY))
