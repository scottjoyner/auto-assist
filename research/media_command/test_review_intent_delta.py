import json
from pathlib import Path
import tempfile
import unittest

from review_freshness import FreshJournal
from review_intent import IntentJournal
from review_intent_witness import witness, witness_pin
from review_intent_delta import canonical, compare_completion
from test_review_intent import TARGET, receipt, digest


class DeltaTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/'journal.db'
        self.j = IntentJournal(self.path, lambda:100)
        self.addCleanup(self.j.close)
        self.j.register('round-001', TARGET, start=100, expiry=110)
        self.j.register('round-002', 'e'*64, start=100, expiry=110)
        self.before = witness(self.path)
        self.j._arm('complete')

    def compare(self, after=None, **kw):
        after = witness(self.path) if after is None else after
        args = dict(expected_before=witness_pin(self.before), expected_after=witness_pin(after),
                    round_context='round-001', target=TARGET, receipt_sha256=digest(receipt()))
        result = json.loads(compare_completion(self.before, after, **(args|kw)))
        self.assertEqual((result['operation_outcome'], result['recovery'], result['publication']),
                         ('UNKNOWN', 'NOT_AUTHORIZED', 'HOLD'))
        return result

    def test_unchanged_snapshot_does_not_clear_intent(self):
        self.assertEqual(self.compare()['observation'], 'UNCHANGED')
        self.assertEqual(self.j.intent(), (3,'complete'))

    def test_matching_receipt_is_observation_only(self):
        FreshJournal.complete(self.j, receipt(), expected_receipt_sha256=digest(receipt()))
        self.assertEqual(self.compare()['observation'], 'MATCHING_RECEIPT_PRESENT')
        self.assertEqual(self.j.intent(), (3,'complete'))
        with self.assertRaisesRegex(RuntimeError, 'HOLD'):
            self.j.complete(receipt(), expected_receipt_sha256=digest(receipt()))

    def test_wrong_receipt_pin_refused(self):
        FreshJournal.complete(self.j, receipt(), expected_receipt_sha256=digest(receipt()))
        with self.assertRaisesRegex(ValueError, 'unexpected round change'):
            self.compare(receipt_sha256='0'*64)

    def test_unrelated_change_refused(self):
        self.j.db.execute("UPDATE review_windows SET expiry=111 WHERE context='round-002'")
        with self.assertRaisesRegex(ValueError, 'unrelated state change'):
            self.compare()

    def test_independent_pin_and_target_required(self):
        for kw in (dict(expected_before='0'*64), dict(expected_after='0'*64), dict(target='0'*64)):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                self.compare(**kw)

    def test_epoch_and_clock_regression_refused(self):
        obj = json.loads(witness(self.path))
        for change in (dict(epoch=4), dict(operation='register'), dict(high=99)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.compare(canonical(obj|change))
