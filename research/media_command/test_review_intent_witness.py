import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from review_intent import IntentJournal
from review_freshness import FreshJournal
from review_intent_witness import witness, witness_pin, MAX_ROUNDS
from test_review_intent import TARGET, receipt, digest


class WitnessTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/'journal.db'
        self.j = IntentJournal(self.path,lambda:100)
        self.addCleanup(self.j.close)
        self.j.register('round-001',TARGET,start=100,expiry=110)

    def inspect(self):
        before = self.path.read_bytes()
        raw = witness(self.path)
        self.assertEqual(before,self.path.read_bytes())
        self.assertEqual(raw,witness(self.path))
        obj = json.loads(raw)
        self.assertEqual((obj['operation_outcome'],obj['recovery'],obj['publication']),
                         ('UNKNOWN','NOT_AUTHORIZED','HOLD'))
        return obj,raw

    def test_pending_intent_is_read_only_and_stays_held(self):
        self.j._arm('complete')
        obj,raw = self.inspect()
        self.assertEqual((obj['epoch'],obj['operation'],obj['high']),(2,'complete',100))
        self.assertEqual(obj['rounds'][0]['state'],'PENDING')
        self.assertEqual(witness_pin(raw),digest(raw))
        with self.assertRaisesRegex(RuntimeError,'HOLD'):
            self.j.complete(receipt(),expected_receipt_sha256=digest(receipt()))

    def test_committed_receipt_under_intent_not_attributed(self):
        self.j._arm('complete')
        FreshJournal.complete(self.j,receipt(),expected_receipt_sha256=digest(receipt()))
        obj,_ = self.inspect()
        self.assertEqual(obj['rounds'][0]['receipt_sha256'],digest(receipt()))
        self.assertEqual(obj['rounds'][0]['state'],'COMMITTED')
        self.assertEqual(self.j.intent(),(2,'complete'))

    def test_missing_file_and_table_never_initialized(self):
        missing = self.path.with_name('missing.db')
        with self.assertRaises(sqlite3.OperationalError):
            witness(missing)
        self.assertFalse(missing.exists())
        self.j.db.execute('DROP TABLE review_intent')
        before = self.path.read_bytes()
        with self.assertRaises(sqlite3.OperationalError):
            witness(self.path)
        self.assertEqual(before,self.path.read_bytes())

    def test_missing_row_and_orphan_window_refused(self):
        self.j.db.execute("INSERT INTO review_windows VALUES('orphan',100,110)")
        with self.assertRaisesRegex(ValueError,'orphan'):
            witness(self.path)
        self.j.db.execute("DELETE FROM review_windows WHERE context='orphan'")
        self.j.db.execute('DELETE FROM review_intent')
        with self.assertRaisesRegex(ValueError,'singleton'):
            witness(self.path)

    def test_corrupt_receipt_refused(self):
        self.j.complete(receipt(),expected_receipt_sha256=digest(receipt()))
        self.j.db.execute('UPDATE rounds SET receipt=?',(b'bad',))
        with self.assertRaisesRegex(ValueError,'pin mismatch'):
            witness(self.path)

    def test_census_bound(self):
        self.j.db.executemany('INSERT INTO rounds(context,target) VALUES(?,?)',
                              [(f'r{i}',f'{i:064x}') for i in range(MAX_ROUNDS)])
        with self.assertRaisesRegex(ValueError,'census bound'):
            witness(self.path)

    def test_state_change_invalidates_witness_pin(self):
        _,old = self.inspect()
        self.j._arm('complete')
        _,new = self.inspect()
        self.assertNotEqual(witness_pin(old),witness_pin(new))
