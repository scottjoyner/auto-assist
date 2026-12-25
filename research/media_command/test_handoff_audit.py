from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from authenticated_completion import AuthenticatedStore
from handoff_reference import Source, accept, audit_handoff, digest, produce
from worker_receipt import tag

KEY = bytes(range(32))
SOURCE = Source(2, 2, bytes((0, 1, 254, 255)))


class HandoffAuditTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "fixture.sqlite"
        self.store = AuthenticatedStore.create(self.path, 100)
        self.addCleanup(self.store.close)
        self.store.claim_worker(0, SOURCE.job(), 120, "worker-a")
        self.handoff = produce(SOURCE, "worker-a", 0, KEY)

    def commit(self):
        return accept(self.store, SOURCE, self.handoff, worker="worker-a", epoch=0,
                      key_for_worker=lambda _: KEY, sample_tick=lambda: 110)

    def audit(self, store=None, source=SOURCE, worker="worker-a", epoch=0):
        return audit_handoff(store or self.store, source, worker=worker, epoch=epoch,
                             key_for_worker=lambda _: KEY)

    def test_audit_after_reopen_and_restart_without_execution(self):
        self.assertEqual(self.commit(), "COMMITTED")
        peer = AuthenticatedStore(self.path)
        self.addCleanup(peer.close)
        peer.restart(0)
        state = peer.state()
        with patch("handoff_reference.execute", side_effect=AssertionError("unexpected execution")):
            self.assertEqual(self.audit(peer), self.handoff)
        self.assertEqual(peer.state(), state)
        self.assertEqual(peer.db.execute("SELECT publication FROM completion").fetchone(), ("HOLD",))

    def test_valid_signature_does_not_prove_recipe(self):
        payload = SOURCE.pgm()
        receipt = replace(self.handoff.receipt, digest=digest(payload), size=len(payload))
        self.assertEqual(self.store.complete_worker(receipt, tag(receipt, KEY), payload=payload,
                          key_for_worker=lambda _: KEY, sample_tick=lambda: 110), "COMMITTED")
        self.assertEqual(self.store.audit_worker(SOURCE.job(), key_for_worker=lambda _: KEY).payload, payload)
        with self.assertRaisesRegex(ValueError, "recipe output"):
            self.audit()

    def test_wrong_source_and_historical_assignment(self):
        self.commit()
        with self.assertRaisesRegex(RuntimeError, "incomplete custody"):
            self.audit(source=Source(1, 4, SOURCE.pixels))
        for kwargs in ({"worker": "worker-b"}, {"epoch": 1}):
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(ValueError, "assignment"):
                self.audit(**kwargs)

    def test_missing_and_corrupt_custody(self):
        with self.assertRaisesRegex(RuntimeError, "incomplete custody"):
            self.audit()
        self.commit()
        self.store.db.execute("UPDATE artifact_custody SET payload=X'00'")
        with self.assertRaisesRegex(ValueError, "authentication"):
            self.audit()

    def test_reject_untyped_source(self):
        with self.assertRaisesRegex(ValueError, "typed source"):
            self.audit(source=SOURCE.pgm())
