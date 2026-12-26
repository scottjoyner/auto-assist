"""Local fixture journal for one-time unified review completion, never admission."""
import hashlib
import json
import re
import sqlite3
from contextlib import contextmanager

LIMIT = 32768
GATES = dict(publication='HOLD', privacy='PENDING', rights='UNVERIFIED')


def pin(value):
    if type(value) is not str or not re.fullmatch('[0-9a-f]{64}', value):
        raise ValueError('invalid pin')
    return value


def context(value):
    if type(value) is not str or not re.fullmatch('[A-Za-z0-9_.-]{1,128}', value):
        raise ValueError('invalid context')
    return value


def checked(data, expected):
    if type(data) is not bytes or not 0 < len(data) <= LIMIT:
        raise ValueError('receipt bounds')
    if hashlib.sha256(data).hexdigest() != pin(expected):
        raise ValueError('receipt pin mismatch')
    obj = json.loads(data)
    if (type(obj) is not dict or json.dumps(obj, sort_keys=True, separators=(',', ':'),
            allow_nan=False).encode('ascii') != data or
            obj.get('schema') != 'mc-unified-review-evidence-v1' or
            any(obj.get(k) != v for k, v in GATES.items()) or
            obj.get('coverage_check') != 'NOT_CHECKED' or
            obj.get('editorial') != 'FRESH_REVIEW_REQUIRED' or
            obj.get('fixture_disposition') not in ('FIXTURE_CLEAR', 'REVIEW_REQUIRED')):
        raise ValueError('invalid HOLD receipt')
    return context(obj.get('context')), pin(obj.get('target_sha256'))


class Journal:
    """Trusted local SQLite file. Caller independently verifies signatures and pins.

    Contexts are globally single-use within this journal. No clock, eviction,
    rollback protection, cross-host coordination or publication authority.
    """
    def __init__(self, path):
        self.db = sqlite3.connect(path, isolation_level=None, timeout=2)
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.execute('''CREATE TABLE IF NOT EXISTS rounds (
            context TEXT PRIMARY KEY, target TEXT NOT NULL UNIQUE,
            receipt_pin TEXT, receipt BLOB,
            CHECK ((receipt_pin IS NULL) = (receipt IS NULL)))''')

    def close(self):
        self.db.close()

    @contextmanager
    def transaction(self):
        self.db.execute('BEGIN IMMEDIATE')
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def register(self, round_context, target):
        """Reserve an independently retained target before completion."""
        context(round_context)
        pin(target)
        with self.transaction():
            try:
                self.db.execute('INSERT INTO rounds(context,target) VALUES(?,?)', (round_context,target))
            except sqlite3.IntegrityError as exc:
                raise ValueError('round or target already registered') from exc

    def complete(self, data, *, expected_receipt_sha256):
        """Commit verified receipt once; exact retry is a non-mutating readback."""
        round_context, target = checked(data, expected_receipt_sha256)
        with self.transaction():
            row = self.db.execute('SELECT target,receipt_pin,receipt FROM rounds WHERE context=?',
                                  (round_context,)).fetchone()
            if row is None or row[0] != target:
                raise ValueError('unregistered round or target mismatch')
            if row[1] is not None:
                if checked(row[2], row[1]) != (round_context, target):
                    raise ValueError('stored receipt scope mismatch')
                if (row[1], row[2]) != (expected_receipt_sha256, data):
                    raise ValueError('round already completed')
                return 'ALREADY_COMMITTED'
            self.db.execute('UPDATE rounds SET receipt_pin=?,receipt=? WHERE context=?',
                            (expected_receipt_sha256,data,round_context))
            return 'COMMITTED'

    def read(self, round_context, *, expected_receipt_sha256):
        context(round_context)
        pin(expected_receipt_sha256)
        row = self.db.execute('SELECT target,receipt_pin,receipt FROM rounds WHERE context=?',
                              (round_context,)).fetchone()
        if row is None or row[1] is None or row[1] != expected_receipt_sha256:
            raise ValueError('receipt not committed or pin mismatch')
        if checked(row[2], row[1]) != (round_context, row[0]):
            raise ValueError('stored receipt scope mismatch')
        return row[2]
