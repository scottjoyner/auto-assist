import sqlite3
from pathlib import Path
import tempfile
import unittest

from review_bound_intent import BoundIntentJournal, registration_pin
from review_intent import IntentJournal
from test_review_intent import TARGET, receipt, digest


class BoundTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/'journal.db'
        self.now = 100
        self.j = self.open()
        self.data = receipt()
        self.pin = digest(self.data)

    def open(self):
        j = BoundIntentJournal(self.path,lambda:self.now)
        self.addCleanup(j.close)
        return j

    def register(self):
        self.j.register('round-001',TARGET,start=100,expiry=110)

    def complete(self,j=None):
        return (j or self.j).complete(self.data,expected_receipt_sha256=self.pin)

    def test_success_clears_binding_and_retry(self):
        self.register()
        self.assertIsNone(self.j.binding())
        self.assertEqual(self.complete(),'COMMITTED')
        self.assertEqual(self.complete(self.open()),'ALREADY_COMMITTED')
        self.assertEqual(self.j.intent(),(3,None))
        self.assertIsNone(self.j.binding())

    def test_full_rollback_retains_exact_request(self):
        self.register()
        self.now = 105
        self.j.db.execute("CREATE TRIGGER fail BEFORE UPDATE ON rounds BEGIN SELECT RAISE(ROLLBACK,'fixture rollback'); END")
        with self.assertRaisesRegex(sqlite3.IntegrityError,'fixture rollback'):
            self.complete()
        self.now = 104
        j = self.open()
        self.assertEqual(j.binding(),(2,'complete','round-001',TARGET,self.pin))
        with self.assertRaisesRegex(RuntimeError,'HOLD'):
            self.complete(j)
        self.assertEqual(j.db.execute('SELECT receipt FROM rounds').fetchone(),(None,))

    def test_registration_abort_retains_window_digest(self):
        self.j.db.execute("CREATE TRIGGER fail BEFORE INSERT ON review_windows BEGIN SELECT RAISE(ABORT,'fixture abort'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.register()
        expected = registration_pin('round-001',TARGET,100,110)
        self.assertNotEqual(expected,registration_pin('round-001',TARGET,100,111))
        self.assertEqual(self.open().binding(),(1,'register','round-001',TARGET,expected))
        self.assertEqual(self.j.db.execute('SELECT count(*) FROM rounds').fetchone(),(0,))

    def test_arm_failure_is_atomic(self):
        self.j.db.execute("CREATE TRIGGER fail BEFORE INSERT ON review_intent_binding BEGIN SELECT RAISE(ABORT,'fixture arm'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.register()
        self.assertEqual(self.j.intent(),(0,None))
        self.assertIsNone(self.j.binding())

    def test_wrong_binding_cannot_disarm(self):
        self.register()
        row = self.j._arm_bound('complete','round-001',TARGET,self.pin)
        with self.assertRaisesRegex(RuntimeError,'ownership mismatch'):
            self.j._finish_bound(row[:-1]+('0'*64,))
        self.assertEqual(self.open().binding(),row)

    def test_missing_binding_refuses_reopen(self):
        self.register()
        self.j._arm_bound('complete','round-001',TARGET,self.pin)
        self.j.db.execute('DELETE FROM review_intent_binding')
        with self.assertRaisesRegex(RuntimeError,'binding mismatch'):
            self.open()

    def test_legacy_pending_intent_not_adopted(self):
        other = IntentJournal(self.path,lambda:100)
        self.addCleanup(other.close)
        other._arm('register')
        with self.assertRaisesRegex(RuntimeError,'binding mismatch'):
            self.open()

    def test_bad_receipt_rejected_before_prearm(self):
        self.register()
        with self.assertRaises(ValueError):
            self.j.complete(self.data,expected_receipt_sha256='0'*64)
        self.assertIsNone(self.j.binding())
        self.assertEqual(self.j.intent(),(1,None))
