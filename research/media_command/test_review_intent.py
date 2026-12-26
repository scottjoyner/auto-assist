import hashlib
import json
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from review_intent import IntentJournal, MAX_TICK
from review_round_journal import GATES

TARGET = 'a'*64


def receipt():
    obj = dict(schema='mc-unified-review-evidence-v1', context='round-001', target_sha256=TARGET,
               candidate_id='b'*64, artifact_sha256='c'*64, captions_sha256='d'*64,
               checks=[], fixture_disposition='FIXTURE_CLEAR', coverage_check='NOT_CHECKED',
               editorial='FRESH_REVIEW_REQUIRED', **GATES)
    return json.dumps(obj,sort_keys=True,separators=(',', ':')).encode('ascii')


def digest(data):
    return hashlib.sha256(data).hexdigest()


CHILD = '''
import os, signal, sys
from review_intent import IntentJournal
from test_review_intent import receipt, digest
class Crash(IntentJournal):
    def _arm(self, operation):
        epoch = super()._arm(operation)
        if sys.argv[2] == 'armed':
            print('armed', flush=True)
            os.kill(os.getpid(), signal.SIGKILL)
        return epoch
    def _finish(self, epoch, operation):
        print('committed', flush=True)
        os.kill(os.getpid(), signal.SIGKILL)
j = Crash(sys.argv[1], lambda: 105)
data = receipt()
j.complete(data, expected_receipt_sha256=digest(data))
raise RuntimeError('expected process death')
'''


class IntentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/'journal.db'
        self.now = 100
        self.j = self.open()
        self.data = receipt()
        self.pin = digest(self.data)

    def open(self):
        j = IntentJournal(self.path, lambda: self.now)
        self.addCleanup(j.close)
        return j

    def register(self):
        self.j.register('round-001',TARGET,start=100,expiry=110)

    def complete(self, j=None):
        return (j or self.j).complete(self.data,expected_receipt_sha256=self.pin)

    def test_success_and_retry_clear_intent(self):
        self.assertEqual(self.j.intent(),(0,None))
        self.register()
        self.assertEqual(self.j.intent(),(1,None))
        self.assertEqual(self.complete(),'COMMITTED')
        reopened = self.open()
        self.assertEqual(self.complete(reopened),'ALREADY_COMMITTED')
        self.assertEqual(reopened.intent(),(3,None))

    def test_full_rollback_preserves_prearm_and_blocks_reopen(self):
        self.register()
        self.now = 105
        self.j.db.execute("CREATE TRIGGER fail_update BEFORE UPDATE ON rounds BEGIN SELECT RAISE(ROLLBACK,'fixture rollback'); END")
        with self.assertRaisesRegex(sqlite3.IntegrityError,'fixture rollback'):
            self.complete()
        self.assertEqual(self.j.db.execute('SELECT high FROM review_clock').fetchone(),(100,))
        self.assertEqual(self.j.db.execute('SELECT receipt FROM rounds').fetchone(),(None,))
        self.j.db.execute('DROP TRIGGER fail_update')
        self.now = 104
        reopened = self.open()
        self.assertEqual(reopened.intent(),(2,'complete'))
        with self.assertRaisesRegex(RuntimeError,'HOLD'):
            self.complete(reopened)
        self.assertEqual(reopened.db.execute('SELECT receipt FROM rounds').fetchone(),(None,))

    def test_second_writer_cannot_claim_armed_epoch(self):
        self.register()
        epoch = self.j._arm('complete')
        other = self.open()
        with self.assertRaisesRegex(RuntimeError,'HOLD'):
            self.complete(other)
        with self.assertRaisesRegex(RuntimeError,'ownership mismatch'):
            self.j._finish(epoch-1,'complete')
        self.assertEqual(other.intent(),(epoch,'complete'))

    def test_policy_refusal_conservatively_holds_all_writers(self):
        self.register()
        self.now = 110
        with self.assertRaisesRegex(ValueError,'outside review window'):
            self.complete()
        self.assertEqual(self.j.intent(),(2,'complete'))
        self.assertEqual(self.j.db.execute('SELECT high FROM review_clock').fetchone(),(110,))
        with self.assertRaisesRegex(RuntimeError,'HOLD'):
            self.complete(self.open())

    def crash(self, phase):
        self.register()
        result = subprocess.run([sys.executable,'-B','-c',CHILD,str(self.path),phase],
                                cwd=Path(__file__).resolve().parent,stdin=subprocess.DEVNULL,
                                capture_output=True,timeout=5,check=False)
        self.assertEqual(result.returncode,-signal.SIGKILL,result.stderr)
        self.assertEqual(result.stdout,(phase+'\n').encode())
        self.assertEqual(result.stderr,b'')
        j = self.open()
        self.assertEqual(j.db.execute('PRAGMA integrity_check').fetchone(),('ok',))
        self.assertEqual(j.intent(),(2,'complete'))
        with self.assertRaisesRegex(RuntimeError,'HOLD'):
            self.complete(j)
        return j

    def test_process_death_after_prearm_before_operation(self):
        j = self.crash('armed')
        self.assertEqual(j.db.execute('SELECT receipt FROM rounds').fetchone(),(None,))

    def test_process_death_after_receipt_commit_before_disarm(self):
        j = self.crash('committed')
        self.assertEqual(j.read('round-001',expected_receipt_sha256=self.pin),self.data)

    def test_missing_state_is_not_reinitialized(self):
        self.j.db.execute('DELETE FROM review_intent')
        with self.assertRaisesRegex(RuntimeError,'invalid persisted intent'):
            self.open()
        with self.assertRaisesRegex(RuntimeError,'invalid persisted intent'):
            self.complete()

    def test_epoch_overflow_does_not_wrap(self):
        self.j.db.execute('UPDATE review_intent SET epoch=?',(MAX_TICK,))
        with self.assertRaises(OverflowError):
            self.register()
        self.assertEqual(self.j.intent(),(MAX_TICK,None))
        self.assertEqual(self.j.db.execute('SELECT count(*) FROM rounds').fetchone(),(0,))

    def test_failed_disarm_preserves_receipt_and_hold(self):
        self.register()
        self.j.db.execute("CREATE TRIGGER fail_clear BEFORE UPDATE ON review_intent WHEN NEW.operation IS NULL BEGIN SELECT RAISE(ABORT,'fixture clear failure'); END")
        with self.assertRaisesRegex(sqlite3.IntegrityError,'fixture clear failure'):
            self.complete()
        j = self.open()
        self.assertEqual(j.intent(),(2,'complete'))
        self.assertEqual(j.read('round-001',expected_receipt_sha256=self.pin),self.data)
        with self.assertRaisesRegex(RuntimeError,'HOLD'):
            self.complete(j)
