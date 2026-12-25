from dataclasses import replace
import hashlib
from pathlib import Path
import sqlite3
import tempfile
import unittest

from authenticated_completion import AuthenticatedStore
from completion_reference import CompletionStore, Evidence
from custody_reference import Custody
from restart_reference import StaleEpoch
from worker_receipt import Receipt, tag

KEY = bytes(range(32))
PAYLOAD = b"synthetic custody fixture"
R = Receipt("worker-a", "job", 0, hashlib.sha256(PAYLOAD).hexdigest(), len(PAYLOAD))
SIG = tag(R, KEY)


class CustodyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "fixture.sqlite"
        self.store = AuthenticatedStore.create(self.path, 100)
        self.addCleanup(self.store.close)
        self.store.claim_worker(0, "job", 120, "worker-a")

    def peer(self):
        p = AuthenticatedStore(self.path)
        self.addCleanup(p.close)
        return p

    def finish(self, store=None, sample=lambda: 110):
        return (store or self.store).complete_worker(R, SIG, key_for_worker=lambda _: KEY,
                                                     payload=PAYLOAD, sample_tick=sample)

    def audit(self, store=None):
        return (store or self.store).audit_worker("job", key_for_worker=lambda _: KEY)

    def assert_empty(self):
        p = self.peer()
        for table in ("completion", "artifact_custody"):
            self.assertEqual(p.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
        self.assertEqual(p.db.execute("SELECT state FROM lease").fetchone(), ("active",))
        self.assertEqual(p.state(), (0, 100))

    def test_commit_reopen_and_replay(self):
        self.assertEqual(self.finish(), "COMMITTED")
        p = self.peer()
        self.assertEqual(self.audit(p), Custody(R, SIG, PAYLOAD))
        self.assertEqual(p.restart(0).expired, 0)
        before = p.state()
        self.assertEqual(self.finish(p, sample=lambda: self.fail()), "EXACT_REPLAY")
        self.assertEqual(self.audit(p), Custody(R, SIG, PAYLOAD))
        self.assertEqual(p.state(), before)
        self.assertEqual(p.db.execute("SELECT count(*) FROM artifact_custody").fetchone()[0], 1)

    def test_ignored_custody_insert_rollback(self):
        self.store.db.execute("CREATE TRIGGER ignore_custody BEFORE INSERT ON artifact_custody BEGIN SELECT RAISE(IGNORE); END")
        with self.assertRaisesRegex(RuntimeError, "custody write mismatch"):
            self.finish()
        self.assert_empty()

    def test_corrupt_custody_insert_rollback(self):
        self.store.db.execute("CREATE TRIGGER corrupt_custody AFTER INSERT ON artifact_custody BEGIN UPDATE artifact_custody SET payload=X'00'; END")
        with self.assertRaisesRegex(RuntimeError, "custody readback mismatch"):
            self.finish()
        self.assert_empty()

    def test_custody_failure_rolls_back_completion(self):
        self.store.db.execute("CREATE TRIGGER fail_custody BEFORE INSERT ON artifact_custody BEGIN SELECT RAISE(ABORT, 'fixture'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.finish()
        self.assert_empty()

    def test_missing_custody_cannot_be_backfilled_by_replay(self):
        self.finish()
        self.store.db.execute("DELETE FROM artifact_custody")
        with self.assertRaises(RuntimeError):
            self.audit()
        with self.assertRaisesRegex(RuntimeError, "custody readback mismatch"):
            self.finish(sample=lambda: self.fail())
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM artifact_custody").fetchone()[0], 0)

    def test_payload_tamper_rejected_on_audit_and_replay(self):
        self.finish()
        self.store.db.execute("UPDATE artifact_custody SET payload=?", (b"x" * len(PAYLOAD),))
        with self.assertRaises(ValueError):
            self.audit()
        with self.assertRaises(RuntimeError):
            self.finish()

    def test_canonical_and_signature_tamper(self):
        self.finish()
        self.store.db.execute("UPDATE artifact_custody SET canonical=X'00'")
        with self.assertRaisesRegex(RuntimeError, "canonical"):
            self.audit()
        self.store.db.execute("UPDATE artifact_custody SET canonical=?,signature=?", (R.canonical(), b"x" * 32))
        with self.assertRaises(ValueError):
            self.audit()

    def test_stale_and_expired_never_store_bytes(self):
        with self.assertRaisesRegex(RuntimeError, "expired"):
            self.finish(sample=lambda: 120)
        self.assert_empty()
        self.store.restart(0)
        with self.assertRaises(StaleEpoch):
            self.finish()
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM artifact_custody").fetchone()[0], 0)

    def test_legacy_assigned_completion_not_backfilled(self):
        legacy = CompletionStore(self.path)
        self.addCleanup(legacy.close)
        legacy.complete(Evidence(R.job, R.epoch, R.digest, R.size), lambda _: True, lambda: 110)
        with self.assertRaises(RuntimeError):
            self.finish()
        with self.assertRaises(RuntimeError):
            self.audit()

    def test_audit_refuses_wrong_key_and_assignment(self):
        self.finish()
        with self.assertRaises(ValueError):
            self.store.audit_worker("job", key_for_worker=lambda _: b"x" * 32)
        self.store.db.execute("UPDATE worker_assignment SET worker='worker-b'")
        with self.assertRaises(RuntimeError):
            self.audit()
