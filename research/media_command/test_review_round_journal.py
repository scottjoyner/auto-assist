import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import threading
import unittest

from review_round_journal import Journal, GATES

TARGET = 'a'*64


def receipt(**changes):
    obj = dict(schema='mc-unified-review-evidence-v1', context='round-001', target_sha256=TARGET,
               candidate_id='b'*64, artifact_sha256='c'*64, captions_sha256='d'*64,
               checks=[], fixture_disposition='FIXTURE_CLEAR', coverage_check='NOT_CHECKED',
               editorial='FRESH_REVIEW_REQUIRED', **GATES)
    return json.dumps(obj|changes, sort_keys=True, separators=(',', ':')).encode('ascii')


def digest(data):
    return hashlib.sha256(data).hexdigest()


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)/'rounds.db'
        self.j = Journal(self.path)
        self.addCleanup(self.j.close)
        self.j.register('round-001', TARGET)
        self.data = receipt()

    def complete(self, data=None):
        data = self.data if data is None else data
        return self.j.complete(data, expected_receipt_sha256=digest(data))

    def test_commit_retry_and_restart(self):
        self.assertEqual(self.complete(), 'COMMITTED')
        self.assertEqual(self.complete(), 'ALREADY_COMMITTED')
        reopened = Journal(self.path)
        try:
            self.assertEqual(reopened.read('round-001', expected_receipt_sha256=digest(self.data)), self.data)
            self.assertEqual(reopened.complete(self.data, expected_receipt_sha256=digest(self.data)), 'ALREADY_COMMITTED')
        finally:
            reopened.close()

    def test_unregistered_wrong_target_and_wrong_pin(self):
        for bad in (receipt(context='other'), receipt(target_sha256='f'*64)):
            with self.assertRaises(ValueError):
                self.complete(bad)
        with self.assertRaises(ValueError):
            self.j.complete(self.data, expected_receipt_sha256='0'*64)
        self.assertEqual(self.complete(), 'COMMITTED')

    def test_duplicate_registration_before_and_after_completion(self):
        for _ in range(2):
            for args in (('round-001',TARGET), ('round-001','f'*64), ('other',TARGET)):
                with self.assertRaises(ValueError):
                    self.j.register(*args)
            self.complete()

    def test_conflicting_second_receipt_does_not_overwrite(self):
        self.complete()
        with self.assertRaisesRegex(ValueError,'already completed'):
            self.complete(receipt(fixture_disposition='REVIEW_REQUIRED'))
        self.assertEqual(self.j.read('round-001',expected_receipt_sha256=digest(self.data)),self.data)

    def test_gate_and_canonical_refusals(self):
        for bad in (receipt(publication='OPEN'), receipt(privacy='PASS'), receipt(rights='VERIFIED'),
                    receipt(coverage_check='PASS'), receipt(editorial='APPROVED'),
                    receipt(schema='other'), self.data+b' ', b'x'*32769):
            with self.subTest(bad=bad[:40]), self.assertRaises(ValueError):
                self.complete(bad)
        self.assertEqual(self.complete(), 'COMMITTED')

    def test_pending_read_and_corrupt_readback(self):
        with self.assertRaises(ValueError):
            self.j.read('round-001',expected_receipt_sha256=digest(self.data))
        self.complete()
        self.j.db.execute('UPDATE rounds SET receipt=?', (b'bad',))
        with self.assertRaises(ValueError):
            self.j.read('round-001',expected_receipt_sha256=digest(self.data))
        with self.assertRaises(ValueError):
            self.complete()

    def test_failed_update_rolls_back(self):
        self.j.db.execute("CREATE TRIGGER fail_update BEFORE UPDATE ON rounds BEGIN SELECT RAISE(ABORT,'fixture failure'); END")
        with self.assertRaisesRegex(Exception,'fixture failure'):
            self.complete()
        self.j.db.execute('DROP TRIGGER fail_update')
        self.assertEqual(self.complete(), 'COMMITTED')

    def test_concurrent_identical_completion(self):
        barrier = threading.Barrier(2)
        def worker():
            j = Journal(self.path)
            try:
                barrier.wait(timeout=2)
                return j.complete(self.data,expected_receipt_sha256=digest(self.data))
            finally:
                j.close()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _:worker(),range(2)))
        self.assertCountEqual(results,['COMMITTED','ALREADY_COMMITTED'])

    def test_concurrent_conflicting_completion(self):
        barrier = threading.Barrier(2)
        values = (self.data,receipt(fixture_disposition='REVIEW_REQUIRED'))
        def worker(data):
            j = Journal(self.path)
            try:
                barrier.wait(timeout=2)
                return j.complete(data,expected_receipt_sha256=digest(data))
            except ValueError as exc:
                return str(exc)
            finally:
                j.close()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(worker,values))
        self.assertCountEqual(results,['COMMITTED','round already completed'])
        winner = values[results.index('COMMITTED')]
        self.assertEqual(self.j.read('round-001',expected_receipt_sha256=digest(winner)),winner)


if __name__ == '__main__':
    unittest.main()
