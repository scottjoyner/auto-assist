import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from review_bound_intent import BoundIntentJournal, registration_pin
from review_bound_observation import observe
from review_freshness import FreshJournal
from review_round_journal import GATES

TARGET = 'a'*64
CTX = 'round-001'


def receipt(disposition='FIXTURE_CLEAR'):
    return json.dumps(dict(schema='mc-unified-review-evidence-v1', context=CTX,
        target_sha256=TARGET, coverage_check='NOT_CHECKED', editorial='FRESH_REVIEW_REQUIRED',
        fixture_disposition=disposition, **GATES),sort_keys=True,separators=(',', ':')).encode('ascii')


def digest(data):
    return hashlib.sha256(data).hexdigest()


class ObservationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/'journal.db'
        self.j = BoundIntentJournal(self.path,lambda:100)
        self.addCleanup(self.j.close)
        self.req = digest(receipt())

    def inspect(self, binding, **kw):
        epoch,kind,ctx,target,request = binding
        args = dict(expected_epoch=epoch, expected_kind=kind, expected_context=ctx,
                    expected_target=target, expected_request=request)
        before = self.path.read_bytes()
        raw = observe(self.path, **(args|kw))
        self.assertEqual(raw, observe(self.path, **(args|kw)))
        self.assertEqual(before,self.path.read_bytes())
        obj = json.loads(raw)
        self.assertEqual((obj['operation_outcome'],obj['recovery'],obj['publication']),
                         ('UNKNOWN','NOT_AUTHORIZED','HOLD'))
        self.assertEqual(self.j.binding(),binding)
        return obj['observation']

    def arm_registration(self):
        return self.j._arm_bound('register',CTX,TARGET,registration_pin(CTX,TARGET,100,110))

    def arm_completion(self):
        self.j.register(CTX,TARGET,start=100,expiry=110)
        return self.j._arm_bound('complete',CTX,TARGET,self.req)

    def test_registration_absent_and_matching_window(self):
        row = self.arm_registration()
        self.assertEqual(self.inspect(row),'ROUND_ABSENT')
        FreshJournal.register(self.j,CTX,TARGET,start=100,expiry=110)
        self.assertEqual(self.inspect(row),'MATCHING_WINDOW_PRESENT')

    def test_different_registration_window(self):
        row = self.arm_registration()
        FreshJournal.register(self.j,CTX,TARGET,start=100,expiry=111)
        self.assertEqual(self.inspect(row),'DIFFERENT_WINDOW_PRESENT')

    def test_completion_absent_and_matching_receipt(self):
        row = self.arm_completion()
        self.assertEqual(self.inspect(row),'RECEIPT_ABSENT')
        FreshJournal.complete(self.j,receipt(),expected_receipt_sha256=self.req)
        self.assertEqual(self.inspect(row),'MATCHING_RECEIPT_PRESENT')
        with self.assertRaisesRegex(RuntimeError,'HOLD'):
            self.j.complete(receipt(),expected_receipt_sha256=self.req)

    def test_different_receipt(self):
        row = self.arm_completion()
        other = receipt('REVIEW_REQUIRED')
        FreshJournal.complete(self.j,other,expected_receipt_sha256=digest(other))
        self.assertEqual(self.inspect(row),'DIFFERENT_RECEIPT_PRESENT')

    def test_wrong_independent_identity(self):
        row = self.arm_completion()
        for change in (dict(expected_epoch=3),dict(expected_kind='register'),
                       dict(expected_context='other'),dict(expected_target='b'*64),
                       dict(expected_request='b'*64)):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError,'identity mismatch'):
                self.inspect(row,**change)

    def test_corrupt_receipt_and_orphan_window(self):
        row = self.arm_completion()
        FreshJournal.complete(self.j,receipt(),expected_receipt_sha256=self.req)
        self.j.db.execute('UPDATE rounds SET receipt=?',(b'bad',))
        with self.assertRaisesRegex(ValueError,'pin mismatch'):
            self.inspect(row)
        self.j.db.execute('DELETE FROM rounds')
        with self.assertRaisesRegex(ValueError,'scope mismatch'):
            self.inspect(row)

    def test_missing_state_and_file_not_created(self):
        row = self.arm_registration()
        self.j.db.execute('DELETE FROM review_intent_binding')
        with self.assertRaisesRegex(ValueError,'identity mismatch'):
            self.inspect(row)
        missing = self.path.with_name('missing.db')
        with self.assertRaises(sqlite3.OperationalError):
            observe(missing,expected_epoch=1,expected_kind='register',expected_context=CTX,
                    expected_target=TARGET,expected_request=row[-1])
        self.assertFalse(missing.exists())

    def test_full_rollback_held_identity_after_reopen(self):
        self.j.register(CTX,TARGET,start=100,expiry=110)
        self.j.sample_tick = lambda:105
        self.j.db.execute("CREATE TRIGGER fail BEFORE UPDATE ON rounds BEGIN SELECT RAISE(ROLLBACK,'fixture rollback'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.j.complete(receipt(),expected_receipt_sha256=self.req)
        row = (2,'complete',CTX,TARGET,self.req)
        self.assertEqual(self.inspect(row),'RECEIPT_ABSENT')
        other = BoundIntentJournal(self.path,lambda:104)
        self.addCleanup(other.close)
        with self.assertRaisesRegex(RuntimeError,'HOLD'):
            other.complete(receipt(),expected_receipt_sha256=self.req)
