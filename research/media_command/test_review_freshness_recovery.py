import hashlib
from pathlib import Path
import sqlite3
import tempfile
import unittest

from review_freshness_recovery import RecoveryJournal
from test_review_freshness import TARGET, receipt


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)/'journal.db'
        self.now = 100
        self.j = self.open()
        self.data = receipt()
        self.pin = hashlib.sha256(self.data).hexdigest()

    def open(self):
        j = RecoveryJournal(self.path, lambda: self.now)
        self.addCleanup(j.close)
        return j

    def register(self, j=None):
        (j or self.j).register('round-001', TARGET, start=100, expiry=110)

    def complete(self, j=None):
        return (j or self.j).complete(self.data, expected_receipt_sha256=self.pin)

    def high(self, j=None):
        return (j or self.j).db.execute('SELECT high FROM review_clock').fetchone()[0]

    def test_receipt_abort_retains_tick_and_latches_writer(self):
        self.register()
        self.now = 105
        self.j.db.execute("CREATE TRIGGER fail_update BEFORE UPDATE ON rounds BEGIN SELECT RAISE(ABORT,'fixture abort'); END")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'fixture abort'):
            self.complete()
        self.assertEqual(self.high(), 105)
        self.assertEqual(self.j.db.execute('SELECT receipt FROM rounds').fetchone(), (None,))
        self.j.db.execute('DROP TRIGGER fail_update')
        with self.assertRaisesRegex(RuntimeError, 'held'):
            self.complete()
        self.now = 104
        with self.assertRaisesRegex(ValueError, 'rollback'):
            self.complete(self.open())
        self.now = 105
        self.assertEqual(self.complete(self.open()), 'COMMITTED')

    def test_registration_partial_write_undone_tick_retained(self):
        self.now = 103
        self.j.db.execute("CREATE TRIGGER fail_window BEFORE INSERT ON review_windows BEGIN SELECT RAISE(ABORT,'window abort'); END")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'window abort'):
            self.register()
        self.assertEqual(self.high(), 103)
        self.assertEqual(self.j.db.execute('SELECT count(*) FROM rounds').fetchone(), (0,))
        self.assertEqual(self.j.db.execute('SELECT count(*) FROM review_windows').fetchone(), (0,))
        self.j.db.execute('DROP TRIGGER fail_window')
        self.register(self.open())
        self.assertEqual(self.j.db.execute('SELECT count(*) FROM rounds').fetchone(), (1,))

    def test_full_rollback_loses_tick_but_instance_holds(self):
        self.register()
        self.now = 105
        self.j.db.execute("CREATE TRIGGER fail_update BEFORE UPDATE ON rounds BEGIN SELECT RAISE(ROLLBACK,'full rollback'); END")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'full rollback'):
            self.complete()
        self.assertEqual(self.high(), 100)
        self.assertEqual(self.j.db.execute('SELECT receipt FROM rounds').fetchone(), (None,))
        self.assertFalse(self.j.db.in_transaction)
        self.j.db.execute('DROP TRIGGER fail_update')
        with self.assertRaisesRegex(RuntimeError, 'held'):
            self.complete()
        # Deliberately expose the unresolved restart limitation, not a PASS
        # for durable recovery from a full transaction rollback.
        self.now = 104
        self.assertEqual(self.complete(self.open()), 'COMMITTED')

    def test_policy_refusal_does_not_latch(self):
        self.register()
        with self.assertRaisesRegex(ValueError, 'already registered'):
            self.register()
        self.assertEqual(self.complete(), 'COMMITTED')
        self.assertEqual(self.complete(), 'ALREADY_COMMITTED')
        self.now = 110
        with self.assertRaisesRegex(ValueError, 'outside review window'):
            self.complete()
        self.assertEqual(self.high(), 110)
        self.assertEqual(self.j.read('round-001', expected_receipt_sha256=self.pin), self.data)

    def test_clock_error_before_savepoint_latches(self):
        self.register()
        self.now = True
        with self.assertRaisesRegex(ValueError, 'invalid review tick'):
            self.complete()
        self.now = 105
        with self.assertRaisesRegex(RuntimeError, 'held'):
            self.complete()
        self.assertEqual(self.high(), 100)

    def test_receipt_commit_conflict_and_readback(self):
        self.register()
        self.assertEqual(self.complete(), 'COMMITTED')
        other = receipt(fixture_disposition='REVIEW_REQUIRED')
        with self.assertRaisesRegex(ValueError, 'already completed'):
            self.j.complete(other, expected_receipt_sha256=hashlib.sha256(other).hexdigest())
        self.assertEqual(self.complete(), 'ALREADY_COMMITTED')
        self.assertEqual(self.j.read('round-001', expected_receipt_sha256=self.pin), self.data)
