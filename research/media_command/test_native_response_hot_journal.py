"""MC-014M.3: bounded local SQLite cache-spill crash qualification."""
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

import native_response_journal as j


def fixture(revision):
    tasks = [dict(role=r, task_sha256=j.digest(r.encode())) for r in ('privacy', 'rights')]
    scope = dict(schema='mc-native-dispatch-response-scope-v1', tasks=tasks,
                 review_scope=dict(review_sequence=revision), inventory_scope='DELIVERY_ONLY',
                 metadata_scan='NOT_CHECKED', source_rights_census='NOT_CHECKED',
                 human_approved=False, **j.GATES)
    scope_pin = j.digest(j.canonical(scope))
    raw = j.canonical(dict(schema='mc-native-dispatch-response-evidence-v1', scope=scope,
                           scope_sha256=scope_pin, checks=tasks, human_approved=False,
                           fixture_padding=str(revision)*24000, **j.GATES))
    return raw, dict(expected_scope_sha256=scope_pin, expected_evidence_sha256=j.digest(raw))


CHILD = r'''
import os
from pathlib import Path
import sys
import native_response_journal as j
from test_native_response_hot_journal import fixture
path = Path(sys.argv[1])
raw, pins = fixture(2)
original = path.read_bytes()
db = j.connect(path, 'rw')
db.execute('PRAGMA cache_size=1')
db.execute('PRAGMA cache_spill=1')
db.execute('BEGIN IMMEDIATE')
# Deliberately exercise SQLite rollback below the immutable-slot API.
db.execute('UPDATE response SET scope=?, evidence=?, body=? WHERE slot=1',
           (pins['expected_scope_sha256'], pins['expected_evidence_sha256'], raw))
assert j.read_slot(db)[2] == raw and db.in_transaction
sidecar = Path(str(path) + '-journal')
assert sidecar.stat().st_size > 512
assert sidecar.read_bytes()[:8] == bytes.fromhex('d9d505f920a163d7')
assert path.read_bytes() != original, 'no physical cache spill observed'
os._exit(74)
'''


class HotJournalTests(unittest.TestCase):
    def test_spilled_uncommitted_update_is_rolled_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'response.sqlite3'
            j.initialize(path)
            raw, pins = fixture(1)
            replacement, new_pins = fixture(2)
            self.assertEqual(j.store(path, raw, **pins), 'STORED')
            original = path.read_bytes()
            child = subprocess.run([sys.executable, '-B', '-c', CHILD, str(path)],
                                   cwd=Path(__file__).resolve().parent,
                                   env={'PATH': os.defpath, 'LC_ALL': 'C'},
                                   capture_output=True, timeout=10)
            self.assertEqual(child.returncode, 74, child.stderr.decode(errors='replace'))
            self.assertEqual(child.stdout + child.stderr, b'')
            self.assertNotEqual(path.read_bytes(), original)
            sidecar = Path(str(path)+'-journal')
            self.assertGreater(sidecar.stat().st_size, 512)
            print(f'child exit=74; database changed; hot sidecar={sidecar.stat().st_size} bytes', flush=True)
            for policy in (pins, new_pins):
                with self.assertRaises(sqlite3.OperationalError) as exc:
                    j.recover(path, **policy)
                self.assertEqual(exc.exception.sqlite_errorcode, sqlite3.SQLITE_READONLY_ROLLBACK)
            self.assertEqual(j.store(path, raw, **pins), 'ALREADY_STORED')
            self.assertFalse(sidecar.exists())
            self.assertEqual(j.recover(path, **pins), raw)
            self.assertEqual(path.read_bytes(), original)
            with self.assertRaisesRegex(ValueError, 'stale'):
                j.recover(path, **new_pins)
            with self.assertRaisesRegex(ValueError, 'conflicting'):
                j.store(path, replacement, **new_pins)
            with sqlite3.connect(path) as db:
                self.assertEqual(db.execute('PRAGMA integrity_check').fetchone(), ('ok',))
                self.assertEqual(db.execute('SELECT count(*) FROM response').fetchone(), (1,))
            print('read-only refused both pins; writable retry restored exact original database', flush=True)
