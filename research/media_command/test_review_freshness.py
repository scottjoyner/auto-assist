import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from review_freshness import FreshJournal, MAX_TICK, MAX_WINDOW
from review_round_journal import Journal, GATES

TARGET = 'a'*64


def receipt(**changes):
    obj = dict(schema='mc-unified-review-evidence-v1', context='round-001', target_sha256=TARGET,
               candidate_id='b'*64, artifact_sha256='c'*64, captions_sha256='d'*64,
               checks=[], fixture_disposition='FIXTURE_CLEAR', coverage_check='NOT_CHECKED',
               editorial='FRESH_REVIEW_REQUIRED', **GATES)
    return json.dumps(obj|changes, sort_keys=True, separators=(',', ':')).encode('ascii')


class FreshnessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)/'journal.db'
        self.now = 100
        self.j = self.open()
        self.data = receipt()
        self.pin = hashlib.sha256(self.data).hexdigest()

    def open(self):
        j = FreshJournal(self.path, lambda: self.now)
        self.addCleanup(j.close)
        return j

    def register(self, **kw):
        self.j.register('round-001', TARGET, **(dict(start=100,expiry=110)|kw))

    def complete(self, j=None):
        return (j or self.j).complete(self.data,expected_receipt_sha256=self.pin)

    def test_inclusive_start_exclusive_end(self):
        self.register()
        self.now = 109
        self.assertEqual(self.complete(),'COMMITTED')
        self.assertEqual(self.complete(),'ALREADY_COMMITTED')
        self.now = 110
        with self.assertRaisesRegex(ValueError,'outside review window'):
            self.complete()
        self.assertEqual(self.j.read('round-001',expected_receipt_sha256=self.pin),self.data)

    def test_expired_refusal_persists_high_water_on_restart(self):
        self.register()
        self.now = 110
        with self.assertRaisesRegex(ValueError,'outside review window'):
            self.complete()
        self.now = 109
        reopened = self.open()
        with self.assertRaisesRegex(ValueError,'rollback'):
            self.complete(reopened)
        self.assertEqual(reopened.db.execute('SELECT receipt FROM rounds').fetchone(),(None,))

    def test_successful_sample_persists_across_connections(self):
        self.register()
        self.now = 105
        self.assertEqual(self.complete(),'COMMITTED')
        self.now = 104
        with self.assertRaisesRegex(ValueError,'rollback'):
            self.complete(self.open())

    def test_future_and_expired_registration(self):
        for window in (dict(start=101,expiry=110),dict(start=90,expiry=100)):
            with self.assertRaisesRegex(ValueError,'registration outside'):
                self.register(**window)
        self.assertEqual(self.j.db.execute('SELECT count(*) FROM rounds').fetchone(),(0,))
        self.register()

    def test_invalid_ticks_and_windows(self):
        for val in (True,-1,1.5,MAX_TICK+1):
            with self.assertRaises(ValueError):
                self.register(start=val)
        for expiry in (100,99,100+MAX_WINDOW+1):
            with self.assertRaises(ValueError):
                self.register(expiry=expiry)
        self.register()
        self.now = True
        with self.assertRaisesRegex(ValueError,'invalid review tick'):
            self.complete()
        self.now = 100
        self.assertEqual(self.complete(),'COMMITTED')

    def test_duplicate_cannot_extend_window(self):
        self.register()
        self.now = 105
        with self.assertRaisesRegex(ValueError,'already registered'):
            self.register(expiry=120)
        self.now = 110
        with self.assertRaisesRegex(ValueError,'outside review window'):
            self.complete()

    def test_legacy_round_without_window_refused(self):
        old = Journal(self.path)
        try:
            old.register('round-001', TARGET)
        finally:
            old.close()
        with self.assertRaisesRegex(ValueError,'window mismatch'):
            self.complete()
        self.assertEqual(self.j.db.execute('SELECT receipt FROM rounds').fetchone(),(None,))

    def test_failed_write_rolls_back_receipt_and_clock(self):
        self.register()
        self.now = 105
        self.j.db.execute("CREATE TRIGGER fail_update BEFORE UPDATE ON rounds BEGIN SELECT RAISE(ABORT,'fixture failure'); END")
        with self.assertRaisesRegex(Exception,'fixture failure'):
            self.complete()
        self.assertEqual(self.j.db.execute('SELECT high FROM review_clock').fetchone(),(100,))
        self.assertEqual(self.j.db.execute('SELECT receipt FROM rounds').fetchone(),(None,))
        self.j.db.execute('DROP TRIGGER fail_update')
        self.assertEqual(self.complete(),'COMMITTED')

    def test_conflicting_receipt_preserves_original(self):
        self.register()
        self.complete()
        other = receipt(fixture_disposition='REVIEW_REQUIRED')
        with self.assertRaisesRegex(ValueError,'already completed'):
            self.j.complete(other,expected_receipt_sha256=hashlib.sha256(other).hexdigest())
        self.assertEqual(self.j.read('round-001',expected_receipt_sha256=self.pin),self.data)
