"""MC-014M.1: real subprocess exits at journal transaction boundaries."""
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

import native_response_journal as journal
from test_native_response_journal import fixture


CHILD = r'''
import os
import sys
from pathlib import Path
import native_response_journal as j
from test_native_response_journal import fixture

path, phase = Path(sys.argv[1]), sys.argv[2]
raw, pins = fixture()
original = j.read_slot
if phase in ('before-insert', 'before-commit'):
    def read_slot(db):
        row = original(db)
        if phase == 'before-insert' and row is None:
            os._exit(71)
        if phase == 'before-commit' and row is not None:
            assert row[2] == raw and db.in_transaction
            os._exit(72)
        return row
    j.read_slot = read_slot
elif phase == 'after-commit':
    connect = j.connect
    class Connection:
        def __init__(self, db):
            self.db = db
        def __getattr__(self, name):
            return getattr(self.db, name)
        def commit(self):
            self.db.commit()
            assert not self.db.in_transaction
            os._exit(73)
    j.connect = lambda path, mode: Connection(connect(path, mode))
else:
    raise AssertionError('unexpected phase')
j.store(path, raw, **pins)
raise AssertionError('exit hook not reached')
'''


class ProcessExitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'response.sqlite3'
        journal.initialize(self.path)
        self.raw, self.pins = fixture()

    def exit_at(self, phase, code):
        child = subprocess.run([sys.executable, '-B', '-c', CHILD, str(self.path), phase],
            cwd=Path(__file__).resolve().parent, env={'PATH': os.defpath, 'LC_ALL': 'C'},
            capture_output=True, timeout=10)
        self.assertEqual(child.returncode, code, child.stderr.decode(errors='replace'))
        self.assertEqual(child.stdout, b'')
        self.assertEqual(child.stderr, b'')

    def census(self, count):
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone(), ('ok',))
            self.assertEqual(db.execute('SELECT count(*) FROM response').fetchone(), (count,))

    def uncommitted(self, phase, code):
        self.exit_at(phase, code)
        # A hot rollback journal may require a writable reopen; no read-only
        # acceptance is permitted, even when SQLite cannot roll back read-only.
        try:
            journal.recover(self.path, **self.pins)
        except ValueError as exc:
            self.assertIn('missing or stale response', str(exc))
            print(phase + ': exit=' + str(code) + ', read-only missing', flush=True)
        except sqlite3.OperationalError as exc:
            self.assertEqual(exc.sqlite_errorcode, sqlite3.SQLITE_READONLY_ROLLBACK)
            print(phase + ': exit=' + str(code) + ', read-only rollback required', flush=True)
        else:
            self.fail('uncommitted response accepted')
        self.assertEqual(journal.store(self.path, self.raw, **self.pins), 'STORED')
        self.assertEqual(journal.recover(self.path, **self.pins), self.raw)
        self.census(1)

    def test_exit_before_insert(self):
        self.uncommitted('before-insert', 71)

    def test_exit_after_insert_and_readback_before_commit(self):
        self.uncommitted('before-commit', 72)

    def test_exit_after_commit_before_acknowledgement(self):
        self.exit_at('after-commit', 73)
        self.assertEqual(journal.recover(self.path, **self.pins), self.raw)
        before = self.path.read_bytes()
        self.assertEqual(journal.store(self.path, self.raw, **self.pins), 'ALREADY_STORED')
        self.assertEqual(self.path.read_bytes(), before)
        other, pins = fixture(2)
        with self.assertRaisesRegex(ValueError, 'conflicting'):
            journal.store(self.path, other, **pins)
        self.assertEqual(journal.recover(self.path, **self.pins), self.raw)
        self.census(1)
        print('after-commit: exit=73, exact recovery and retry', flush=True)
