"""Abrupt process exit controls for a request-bound cooperative journal."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from review_bound_intent import BoundIntentJournal, registration_pin
from review_bound_observation import observe
from review_round_journal import GATES

CTX, TARGET = 'exit-round', 'a'*64


def receipt():
    return json.dumps(dict(schema='mc-unified-review-evidence-v1', context=CTX,
        target_sha256=TARGET, coverage_check='NOT_CHECKED', editorial='FRESH_REVIEW_REQUIRED',
        fixture_disposition='FIXTURE_CLEAR', **GATES),sort_keys=True,separators=(',', ':')).encode('ascii')


def receipt_pin():
    return hashlib.sha256(receipt()).hexdigest()


CHILD = '''import os, sys
from review_bound_intent import BoundIntentJournal
from test_bound_process_exit import CTX, TARGET, receipt, receipt_pin
path, kind, phase = sys.argv[1:]
def sample():
    if phase == 'before':
        os._exit(73)
    return 105
class Interrupted(BoundIntentJournal):
    def _finish_bound(self, row):
        os._exit(74)
j = Interrupted(path, sample)
if kind == 'register':
    j.register(CTX,TARGET,start=100,expiry=110)
else:
    j.complete(receipt(),expected_receipt_sha256=receipt_pin())
raise RuntimeError('unexpected return')
'''


class ProcessExitTests(unittest.TestCase):
    def exercise(self, mode, kind, phase):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'journal.db'
            j = BoundIntentJournal(path,lambda:100)
            try:
                self.assertEqual(j.db.execute('PRAGMA journal_mode='+mode).fetchone()[0],mode.lower())
                if kind == 'complete':
                    j.register(CTX,TARGET,start=100,expiry=110)
            finally:
                j.close()
            child = subprocess.run([sys.executable,'-B','-c',CHILD,str(path),kind,phase],
                                   cwd=Path(__file__).resolve().parent,
                                   stdin=subprocess.DEVNULL,capture_output=True,timeout=10)
            self.assertEqual(child.returncode,73 if phase=='before' else 74,child.stderr.decode())
            epoch = 1 if kind=='register' else 2
            request = registration_pin(CTX,TARGET,100,110) if kind=='register' else receipt_pin()
            policy = dict(expected_epoch=epoch,expected_kind=kind,expected_context=CTX,
                          expected_target=TARGET,expected_request=request)
            raw = observe(path,**policy)
            self.assertEqual(raw,observe(path,**policy))
            obj = json.loads(raw)
            expected = {('register','before'):'ROUND_ABSENT',('register','after'):'MATCHING_WINDOW_PRESENT',
                        ('complete','before'):'RECEIPT_ABSENT',('complete','after'):'MATCHING_RECEIPT_PRESENT'}
            self.assertEqual(obj['observation'],expected[kind,phase])
            self.assertEqual(obj['high'],105 if phase=='after' else (-1 if kind=='register' else 100))
            self.assertEqual((obj['operation_outcome'],obj['recovery'],obj['publication']),
                             ('UNKNOWN','NOT_AUTHORIZED','HOLD'))
            reopened = BoundIntentJournal(path,lambda:104)
            try:
                self.assertEqual(reopened.binding(),(epoch,kind,CTX,TARGET,request))
                with self.assertRaisesRegex(RuntimeError,'HOLD'):
                    reopened.register('other','b'*64,start=100,expiry=110)
                with self.assertRaisesRegex(RuntimeError,'HOLD'):
                    reopened.complete(receipt(),expected_receipt_sha256=receipt_pin())
                self.assertEqual(raw,observe(path,**policy))
            finally:
                reopened.close()

    def test_delete_registration_before(self):
        self.exercise('DELETE','register','before')

    def test_delete_registration_after(self):
        self.exercise('DELETE','register','after')

    def test_delete_completion_before(self):
        self.exercise('DELETE','complete','before')

    def test_delete_completion_after(self):
        self.exercise('DELETE','complete','after')

    def test_wal_registration_before(self):
        self.exercise('WAL','register','before')

    def test_wal_registration_after(self):
        self.exercise('WAL','register','after')

    def test_wal_completion_before(self):
        self.exercise('WAL','complete','before')

    def test_wal_completion_after(self):
        self.exercise('WAL','complete','after')
