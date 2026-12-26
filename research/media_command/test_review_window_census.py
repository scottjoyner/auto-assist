import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from review_bound_intent import BoundIntentJournal
from review_window_census import verify_census, MAX_ROUNDS

A = ('first', 'a'*64, 100, 110)
B = ('second', 'b'*64, 100, 120)


class CensusTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/'journal.db'
        self.j = BoundIntentJournal(self.path, lambda:100)
        self.addCleanup(self.j.close)

    def register(self, row):
        c,t,s,e = row
        self.j.register(c,t,start=s,expiry=e)

    def test_empty_then_exact_census(self):
        self.assertEqual(json.loads(verify_census(self.path,retained=()))['windows'],[])
        self.register(B)
        self.register(A)
        before = self.path.read_bytes()
        raw = verify_census(self.path,retained=(B,A))
        self.assertEqual(raw,verify_census(self.path,retained=(A,B)))
        obj = json.loads(raw)
        self.assertEqual(obj['retained_expiries'],[110,120])
        self.assertEqual((obj['recovery'],obj['publication']),('NOT_AUTHORIZED','HOLD'))
        self.assertEqual(before,self.path.read_bytes())

    def test_missing_extra_and_same_count_substitution(self):
        self.register(A)
        for rows in ((),(A,B),(B,), (('first','a'*64,100,111),)):
            with self.subTest(rows=rows),self.assertRaisesRegex(ValueError,'census mismatch'):
                verify_census(self.path,retained=rows)

    def test_duplicate_identity_and_bounds(self):
        for rows in ((A,A),(A,('second','a'*64,100,120)), (A,)* (MAX_ROUNDS+1), [A]):
            with self.subTest(rows=len(rows)),self.assertRaises(ValueError):
                verify_census(self.path,retained=rows)

    def test_orphan_and_missing_window(self):
        self.register(A)
        self.j.db.execute("INSERT INTO review_windows VALUES('orphan',100,110)")
        with self.assertRaisesRegex(ValueError,'orphan'):
            verify_census(self.path,retained=(A,))
        self.j.db.execute("DELETE FROM review_windows")
        with self.assertRaises(ValueError):
            verify_census(self.path,retained=(A,))

    def test_uncommitted_window_not_visible(self):
        self.register(A)
        self.j.db.execute('BEGIN IMMEDIATE')
        try:
            self.j.db.execute('INSERT INTO rounds(context,target) VALUES(?,?)',B[:2])
            self.j.db.execute('INSERT INTO review_windows VALUES(?,?,?)',(B[0],*B[2:]))
            self.assertEqual(json.loads(verify_census(self.path,retained=(A,)))['retained_expiries'],[110])
            with self.assertRaisesRegex(ValueError,'census mismatch'):
                verify_census(self.path,retained=(A,B))
        finally:
            self.j.db.rollback()

    def test_pending_intent_unchanged_and_missing_db(self):
        self.register(A)
        row = self.j._arm_bound('complete',A[0],A[1],'c'*64)
        verify_census(self.path,retained=(A,))
        self.assertEqual(self.j.binding(),row)
        missing = self.path.with_name('missing.db')
        with self.assertRaises(sqlite3.OperationalError):
            verify_census(missing,retained=())
        self.assertFalse(missing.exists())
