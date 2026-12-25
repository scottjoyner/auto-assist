from dataclasses import replace
import hashlib
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from authenticated_completion import AuthenticatedStore
from completion_reference import CompletionStore, Evidence
from restart_reference import StaleEpoch
from worker_receipt import Receipt, tag, verify

PAYLOAD = b"synthetic artifact"
KEYS = {"worker-a": bytes(range(32)), "worker-b": bytes(reversed(range(32)))}
RECEIPT = Receipt("worker-a", "job", 0, hashlib.sha256(PAYLOAD).hexdigest(), len(PAYLOAD))


class AuthenticatedCompletionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "fixture.sqlite"
        self.store = AuthenticatedStore.create(self.path, 100)
        self.addCleanup(self.store.close)
        self.store.claim_worker(0, "job", 120, "worker-a")

    def peer(self):
        peer = AuthenticatedStore(self.path)
        self.addCleanup(peer.close)
        return peer

    def finish(self, receipt=RECEIPT, signature=None, payload=PAYLOAD, key_for_worker=KEYS.__getitem__, sample=lambda: 110, store=None):
        if signature is None:
            signature = tag(receipt, KEYS[receipt.worker])
        return (store or self.store).complete_worker(receipt, signature, key_for_worker=key_for_worker,
                                                     payload=payload, sample_tick=sample)

    def count(self):
        return self.store.db.execute("SELECT count(*) FROM completion").fetchone()[0]

    def test_commit_reopen_and_authenticated_historical_replay(self):
        self.assertEqual(self.finish(), "COMMITTED")
        p = self.peer()
        p.restart(0)
        self.assertEqual(self.finish(store=p, sample=lambda: self.fail()), "EXACT_REPLAY")
        self.assertEqual(self.count(), 1)
        self.assertEqual(p.db.execute("SELECT worker FROM worker_assignment").fetchone(), ("worker-a",))
        self.assertEqual(p.db.execute("SELECT publication FROM completion").fetchone(), ("HOLD",))

    def test_wrong_worker_with_valid_own_tag(self):
        with self.assertRaisesRegex(ValueError, "assignment"):
            self.finish(replace(RECEIPT, worker="worker-b"))
        self.assertEqual(self.count(), 0)

    def test_invalid_tag_and_payload(self):
        for kwargs in ({"signature": b"x" * 32}, {"payload": b"changed"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.finish(**kwargs)
        self.assertEqual(self.count(), 0)

    def test_replay_requires_authentication_and_artifact(self):
        self.finish()
        self.peer().restart(0)
        for kwargs in ({"signature": b"x" * 32}, {"payload": b"changed"},
                       {"receipt": replace(RECEIPT, worker="worker-b")},
                       {"key_for_worker": lambda _: b"x" * 32}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.finish(**kwargs, sample=lambda: self.fail())
        self.assertEqual(self.count(), 1)

    def test_revoked_key_rejects_replay(self):
        self.finish()
        def revoked(_):
            raise PermissionError("fixture revoked")
        with self.assertRaises(PermissionError):
            self.finish(key_for_worker=revoked)
        self.assertEqual(self.count(), 1)

    def test_restart_during_verification(self):
        p = self.peer()
        def interleave(*args, **kwargs):
            result = verify(*args, **kwargs)
            p.restart(0)
            return result
        with patch("authenticated_completion.verify", side_effect=interleave):
            with self.assertRaises(StaleEpoch):
                self.finish()
        self.assertEqual(self.count(), 0)

    def test_assignment_change_during_verification(self):
        p = self.peer()
        def interleave(*args, **kwargs):
            result = verify(*args, **kwargs)
            p.db.execute("UPDATE worker_assignment SET worker='worker-b' WHERE job='job'")
            return result
        with patch("authenticated_completion.verify", side_effect=interleave):
            with self.assertRaisesRegex(ValueError, "assignment"):
                self.finish()
        self.assertEqual(self.count(), 0)

    def test_expiry_and_conflicting_replay(self):
        with self.assertRaisesRegex(RuntimeError, "expired"):
            self.finish(sample=lambda: 120)
        self.finish()
        other = b"other"
        receipt = replace(RECEIPT, digest=hashlib.sha256(other).hexdigest(), size=len(other))
        with self.assertRaisesRegex(ValueError, "conflicting"):
            self.finish(receipt, payload=other)
        self.assertEqual(self.count(), 1)

    def test_claim_assignment_rollback(self):
        self.store.db.execute("CREATE TRIGGER ignore_assignment BEFORE INSERT ON worker_assignment BEGIN SELECT RAISE(IGNORE); END")
        with self.assertRaisesRegex(RuntimeError, "assignment readback"):
            self.store.claim_worker(0, "other", 130, "worker-b")
        p = self.peer()
        self.assertIsNone(p.db.execute("SELECT job FROM lease WHERE job='other'").fetchone())
        self.assertIsNone(p.db.execute("SELECT job FROM worker_assignment WHERE job='other'").fetchone())

    def test_legacy_completion_not_authenticated(self):
        legacy = CompletionStore(self.path)
        self.addCleanup(legacy.close)
        legacy.claim(0, "legacy", 130)
        legacy.complete(Evidence("legacy", 0, RECEIPT.digest, RECEIPT.size), lambda _: True, lambda: 105)
        with self.assertRaisesRegex(ValueError, "assignment"):
            self.finish(replace(RECEIPT, job="legacy"))
        self.assertEqual(self.count(), 1)

    def test_unauthenticated_api_and_duplicate_assignment(self):
        with self.assertRaises(RuntimeError):
            self.store.claim(0, "other", 130)
        with self.assertRaises(RuntimeError):
            self.store.complete(Evidence("job", 0, RECEIPT.digest, RECEIPT.size), lambda _: True, lambda: 110)
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.claim_worker(0, "job", 130, "worker-b")
        self.assertEqual(self.finish(), "COMMITTED")
