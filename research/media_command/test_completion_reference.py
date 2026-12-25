from pathlib import Path
import sqlite3
import tempfile
import unittest

from completion_reference import CompletionStore, Evidence
from restart_reference import StaleEpoch


class CompletionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "fixture.sqlite"
        self.store = CompletionStore.create(self.path, 100)
        self.addCleanup(self.store.close)
        self.store.claim(0, "job", 120)
        self.e = Evidence("job", 0, "a" * 64, 123)

    def peer(self):
        p = CompletionStore(self.path)
        self.addCleanup(p.close)
        return p

    def complete(self, verify=lambda _: True, sample=lambda: 110):
        return self.store.complete(self.e, verify, sample)

    def count(self):
        return self.store.db.execute("SELECT count(*) FROM completion").fetchone()[0]

    def test_commit_reopen_and_replay_after_restart(self):
        self.assertEqual(self.complete(), "COMMITTED")
        self.assertEqual(self.count(), 1)
        p = self.peer()
        self.assertEqual(p.state(), (0, 110))
        self.assertEqual(p.restart(0).expired, 0)
        self.assertEqual(p.complete(self.e, lambda _: self.fail(), lambda: self.fail()), "EXACT_REPLAY")
        with self.assertRaises(sqlite3.IntegrityError):
            p.claim(1, "job", 130)

    def test_restart_during_verification(self):
        p = self.peer()
        def verify(_):
            p.restart(0)
            return True
        with self.assertRaises(StaleEpoch):
            self.complete(verify)
        self.assertEqual(self.count(), 0)

    def test_expiry_during_verification(self):
        with self.assertRaisesRegex(RuntimeError, "expired"):
            self.complete(sample=lambda: 120)
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.store.state(), (0, 100))

    def test_unverified_and_exception(self):
        for v in (False, 1, None):
            with self.assertRaises(ValueError):
                self.complete(lambda _: v)
        def fail(_):
            raise OSError("fixture")
        with self.assertRaises(OSError):
            self.complete(fail)
        self.assertEqual(self.count(), 0)

    def test_persisted_clock_advanced_by_peer(self):
        p = self.peer()
        def verify(_):
            p.persist(0, 115)
            return True
        with self.assertRaises(ValueError):
            self.complete(verify)
        self.assertEqual(self.count(), 0)
        self.assertEqual(p.state(), (0, 115))

    def test_conflicting_replay(self):
        self.complete()
        for e in (Evidence("job", 0, "b" * 64, 123), Evidence("job", 0, "a" * 64, 124), Evidence("job", 1, "a" * 64, 123)):
            with self.assertRaises(ValueError):
                self.store.complete(e, lambda _: self.fail(), lambda: self.fail())
        self.assertEqual(self.count(), 1)

    def test_atomic_rollback(self):
        self.store.db.execute("CREATE TRIGGER fail_clock BEFORE UPDATE OF clock ON coordinator BEGIN SELECT RAISE(ABORT, 'fixture'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.complete()
        p = self.peer()
        self.assertEqual(p.db.execute("SELECT count(*) FROM completion").fetchone()[0], 0)
        self.assertEqual(p.db.execute("SELECT state FROM lease").fetchone()[0], "active")
        self.assertEqual(p.state(), (0, 100))

    def test_competing_completion_during_verification(self):
        p = self.peer()
        def verify(_):
            self.assertEqual(p.complete(self.e, lambda _: True, lambda: 105), "COMMITTED")
            return True
        self.assertEqual(self.complete(verify), "EXACT_REPLAY")
        self.assertEqual(self.count(), 1)
        self.assertEqual(p.state(), (0, 105))

    def test_invalid_evidence(self):
        for args in (("", 0, "a" * 64, 1), ("job", True, "a" * 64, 1), ("job", 0, "A" * 64, 1), ("job", 0, "a" * 64, True)):
            with self.assertRaises(ValueError):
                Evidence(*args)
        with self.assertRaises(ValueError):
            self.store.complete({}, lambda _: True, lambda: 110)

    def test_expired_before_verification(self):
        self.store.persist(0, 120)
        with self.assertRaises(RuntimeError):
            self.complete(lambda _: self.fail())
        self.assertEqual(self.count(), 0)

    def assert_readback_rollback(self, trigger):
        self.store.db.execute(trigger)
        with self.assertRaisesRegex(RuntimeError, "completion readback mismatch"):
            self.complete()
        p = self.peer()
        self.assertEqual(p.db.execute("SELECT count(*) FROM completion").fetchone()[0], 0)
        self.assertEqual(p.db.execute("SELECT epoch,expiry,state FROM lease").fetchone(),
                         (b"\0" * 8, (120).to_bytes(8, "big"), "active"))
        self.assertEqual(p.state(), (0, 100))

    def test_silently_ignored_insert(self):
        self.assert_readback_rollback("CREATE TRIGGER ignore_write BEFORE INSERT ON completion BEGIN SELECT RAISE(IGNORE); END")

    def test_silently_ignored_lease_update(self):
        self.assert_readback_rollback("CREATE TRIGGER ignore_write BEFORE UPDATE OF state ON lease BEGIN SELECT RAISE(IGNORE); END")

    def test_silently_ignored_clock_update(self):
        self.assert_readback_rollback("CREATE TRIGGER ignore_write BEFORE UPDATE OF clock ON coordinator BEGIN SELECT RAISE(IGNORE); END")

    def test_corrupted_receipt_readback(self):
        self.assert_readback_rollback("CREATE TRIGGER corrupt AFTER INSERT ON completion BEGIN UPDATE completion SET size=0 WHERE job=NEW.job; END")

    def test_changed_lease_expiry_readback(self):
        self.assert_readback_rollback("CREATE TRIGGER corrupt AFTER UPDATE OF state ON lease BEGIN UPDATE lease SET expiry=X'0000000000000079' WHERE job=NEW.job; END")
