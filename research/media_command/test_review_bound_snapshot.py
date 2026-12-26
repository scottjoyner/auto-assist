"""Actual cooperative writer and read-only observer transaction boundaries."""
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from review_bound_intent import BoundIntentJournal
from review_bound_observation import observe
from review_freshness import FreshJournal
from review_round_journal import GATES

CTX, TARGET = 'round-snapshot', 'a'*64


def receipt():
    return json.dumps(dict(schema='mc-unified-review-evidence-v1', context=CTX,
        target_sha256=TARGET, coverage_check='NOT_CHECKED', editorial='FRESH_REVIEW_REQUIRED',
        fixture_disposition='FIXTURE_CLEAR', **GATES),sort_keys=True,separators=(',', ':')).encode('ascii')


class SnapshotTests(unittest.TestCase):
    def exercise(self, mode, abort):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'journal.db'
            now = 100
            j = BoundIntentJournal(path,lambda:now)
            try:
                self.assertEqual(j.db.execute('PRAGMA journal_mode='+mode).fetchone()[0],mode.lower())
                j.register(CTX,TARGET,start=100,expiry=110)
                data = receipt()
                pin = hashlib.sha256(data).hexdigest()
                binding = j._arm_bound('complete',CTX,TARGET,pin)
                policy = dict(zip(('expected_epoch','expected_kind','expected_context','expected_target','expected_request'),binding,strict=True))
                seen = []

                def read():
                    obj = json.loads(observe(path,**policy))
                    self.assertEqual((obj['operation_outcome'],obj['recovery'],obj['publication']),
                                     ('UNKNOWN','NOT_AUTHORIZED','HOLD'))
                    return obj['observation'],obj['high']

                def inside_write():
                    # AFTER UPDATE sees the writer's new receipt, while a separate
                    # read-only connection must see the earlier committed snapshot.
                    self.assertEqual(j.db.execute('SELECT receipt FROM rounds').fetchone(),(data,))
                    seen.append(read())
                    return 1

                j.db.create_function('fixture_observe',0,inside_write)
                suffix = "; SELECT RAISE(ROLLBACK,'fixture rollback')" if abort else ''
                j.db.execute('CREATE TRIGGER observe_write AFTER UPDATE ON rounds BEGIN SELECT fixture_observe()'+suffix+'; END')
                self.assertEqual(read(),('RECEIPT_ABSENT',100))
                now = 105
                if abort:
                    with self.assertRaisesRegex(sqlite3.IntegrityError,'fixture rollback'):
                        FreshJournal.complete(j,data,expected_receipt_sha256=pin)
                    expected = ('RECEIPT_ABSENT',100)
                else:
                    self.assertEqual(FreshJournal.complete(j,data,expected_receipt_sha256=pin),'COMMITTED')
                    expected = ('MATCHING_RECEIPT_PRESENT',105)
                self.assertEqual(seen,[('RECEIPT_ABSENT',100)])
                self.assertEqual(read(),expected)
                self.assertEqual(j.binding(),binding)
                with self.assertRaisesRegex(RuntimeError,'HOLD'):
                    j.complete(data,expected_receipt_sha256=pin)
            finally:
                j.close()

    def test_delete_commit(self):
        self.exercise('DELETE',False)

    def test_delete_rollback(self):
        self.exercise('DELETE',True)

    def test_wal_commit(self):
        self.exercise('WAL',False)

    def test_wal_rollback(self):
        self.exercise('WAL',True)
