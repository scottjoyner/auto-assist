"""Abrupt process-death qualification of the local review journal (POSIX)."""
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest

from review_round_journal import Journal
from test_review_round_journal import TARGET, digest, receipt


CHILD = '''
from contextlib import contextmanager
import os
import signal
import sys
from review_round_journal import Journal
from test_review_round_journal import receipt, digest, TARGET

class CrashJournal(Journal):
    @contextmanager
    def transaction(self):
        self.db.execute('BEGIN IMMEDIATE')
        yield
        if sys.argv[2] == 'before':
            print('BEFORE_COMMIT', flush=True)
        else:
            self.db.commit()
            print('AFTER_COMMIT', flush=True)
        os.kill(os.getpid(), signal.SIGKILL)

j = CrashJournal(sys.argv[1])
if sys.argv[3] == 'register':
    j.register('round-002', 'e'*64)
else:
    data = receipt()
    j.complete(data, expected_receipt_sha256=digest(data))
raise RuntimeError('crash injection did not terminate')
'''


class CrashTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)/'rounds.db'
        j = Journal(self.path)
        try:
            j.register('round-001', TARGET)
        finally:
            j.close()
        self.data = receipt()
        self.pin = digest(self.data)

    def crash(self, phase, operation='complete'):
        # Same interpreter, exact local modules, no shell or external service.
        result = subprocess.run([sys.executable, '-B', '-c', CHILD, str(self.path), phase, operation],
                                cwd=Path(__file__).resolve().parent, stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=5, check=False)
        self.assertEqual(result.returncode, -signal.SIGKILL, result.stderr)
        self.assertEqual(result.stdout, (phase.upper()+'_COMMIT\n').encode())
        self.assertEqual(result.stderr, b'')

    def reopen(self):
        j = Journal(self.path)
        self.addCleanup(j.close)
        self.assertEqual(j.db.execute('PRAGMA integrity_check').fetchone(), ('ok',))
        return j

    def test_killed_before_commit_rolls_back_and_allows_retry(self):
        self.crash('before')
        j = self.reopen()
        with self.assertRaisesRegex(ValueError, 'not committed'):
            j.read('round-001', expected_receipt_sha256=self.pin)
        self.assertEqual(j.complete(self.data, expected_receipt_sha256=self.pin), 'COMMITTED')
        self.assertEqual(j.read('round-001', expected_receipt_sha256=self.pin), self.data)

    def test_killed_after_commit_recovers_and_fences_conflict(self):
        self.crash('after')
        j = self.reopen()
        self.assertEqual(j.read('round-001', expected_receipt_sha256=self.pin), self.data)
        self.assertEqual(j.complete(self.data, expected_receipt_sha256=self.pin), 'ALREADY_COMMITTED')
        other = receipt(fixture_disposition='REVIEW_REQUIRED')
        with self.assertRaisesRegex(ValueError, 'already completed'):
            j.complete(other, expected_receipt_sha256=digest(other))
        self.assertEqual(j.read('round-001', expected_receipt_sha256=self.pin), self.data)

    def test_registration_crash_before_commit_is_retryable(self):
        self.crash('before', 'register')
        j = self.reopen()
        j.register('round-002', 'e'*64)
        self.assertEqual(j.db.execute('SELECT count(*) FROM rounds').fetchone(), (2,))

    def test_registration_crash_after_commit_preserves_reservation(self):
        self.crash('after', 'register')
        j = self.reopen()
        with self.assertRaisesRegex(ValueError, 'already registered'):
            j.register('round-002', 'e'*64)
        with self.assertRaisesRegex(ValueError, 'already registered'):
            j.register('round-003', 'e'*64)
        self.assertEqual(j.db.execute('SELECT count(*) FROM rounds').fetchone(), (2,))
