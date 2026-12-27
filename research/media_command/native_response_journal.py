"""MC-014M: one bounded, already-authenticated dispatch response per journal.

The caller must retain independent pins and supply the current response scope.
This is byte recovery, not HMAC authentication, media audit or publication.
SQLite FULL synchronous rollback journal; no power-loss guarantee is asserted.
"""
import hashlib
import hmac
import json
import re
import sqlite3
from pathlib import Path

MAX_EVIDENCE = 32768
MAX_DB = 256 * 1024
GATES = {'publication': 'HOLD', 'privacy': 'PENDING', 'rights': 'UNVERIFIED'}


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('ascii')


def pin(value):
    if type(value) is not str or re.fullmatch('[0-9a-f]{64}', value) is None:
        raise ValueError('invalid trusted pin')
    return value


def validate(raw, scope_pin, evidence_pin):
    pin(scope_pin); pin(evidence_pin)
    if type(raw) is not bytes or not 1 <= len(raw) <= MAX_EVIDENCE:
        raise ValueError('response byte bounds')
    if not hmac.compare_digest(digest(raw), evidence_pin):
        raise ValueError('response pin mismatch')
    try:
        obj = json.loads(raw)
        if (type(obj) is not dict or canonical(obj) != raw or
                obj.get('schema') != 'mc-native-dispatch-response-evidence-v1' or
                any(obj.get(k) != v for k,v in GATES.items()) or obj.get('human_approved') is not False):
            raise ValueError('response contract refused')
        scope = obj.get('scope')
        if (type(scope) is not dict or scope.get('schema') != 'mc-native-dispatch-response-scope-v1' or
                any(scope.get(k) != v for k,v in GATES.items()) or scope.get('human_approved') is not False or
                obj.get('scope_sha256') != scope_pin or digest(canonical(scope)) != scope_pin or
                scope.get('inventory_scope') != 'DELIVERY_ONLY' or scope.get('metadata_scan') != 'NOT_CHECKED' or
                scope.get('source_rights_census') != 'NOT_CHECKED'):
            raise ValueError('response scope mismatch')
        tasks, checks = scope.get('tasks'), obj.get('checks')
        if type(tasks) is not list or type(checks) is not list or len(tasks) != 2 or len(checks) != 2:
            raise ValueError('response task census')
        for role, task, check in zip(('privacy','rights'), tasks, checks, strict=True):
            if (type(task) is not dict or type(check) is not dict or task.get('role') != role or
                    check.get('role') != role or pin(task.get('task_sha256')) != check.get('task_sha256')):
                raise ValueError('response task mismatch')
        return raw
    except (UnicodeError, RecursionError, TypeError) as exc:
        raise ValueError('invalid response record') from exc


def connect(path, mode):
    path = Path(path)
    if not path.is_file() or path.stat().st_size > MAX_DB:
        raise ValueError('missing or oversized response journal')
    db = sqlite3.connect(path.resolve().as_uri()+'?mode='+mode, uri=True,
                         isolation_level=None, timeout=0.2)
    try:
        db.execute('PRAGMA trusted_schema=OFF')
        if mode == 'rw':
            if db.execute('PRAGMA journal_mode').fetchone() != ('delete',):
                raise ValueError('unexpected journal mode')
            db.execute('PRAGMA synchronous=FULL')
        return db
    except BaseException:
        db.close()
        raise


def initialize(path):
    """Exclusive creation; an existing path is never overwritten."""
    path = Path(path)
    with path.open('xb'):
        pass
    db = connect(path, 'rw')
    try:
        db.execute('BEGIN IMMEDIATE')
        db.execute('CREATE TABLE response (slot INTEGER PRIMARY KEY CHECK(slot=1), scope TEXT NOT NULL, evidence TEXT NOT NULL, body BLOB NOT NULL)')
        db.commit()
    finally:
        db.close()


def read_slot(db):
    # Bound the body before loading it and reject any extra rows.
    rows = db.execute('SELECT slot,scope,evidence,typeof(body),length(body) FROM response LIMIT 2').fetchall()
    if not rows:
        return None
    if len(rows) != 1 or rows[0][0] != 1 or rows[0][3] != 'blob' or not 1 <= rows[0][4] <= MAX_EVIDENCE:
        raise ValueError('response journal census or bounds')
    _, scope, evidence, _, _ = rows[0]
    body = db.execute('SELECT body FROM response WHERE slot=1').fetchone()[0]
    validate(body, scope, evidence)
    return scope, evidence, body


def store(path, raw, *, expected_scope_sha256, expected_evidence_sha256):
    """Store prior authenticated bytes; identical retry is idempotent, conflict refuses."""
    validate(raw, expected_scope_sha256, expected_evidence_sha256)
    target = expected_scope_sha256, expected_evidence_sha256, raw
    db = connect(path, 'rw')
    try:
        db.execute('BEGIN IMMEDIATE')
        existing = read_slot(db)
        if existing is not None:
            if existing != target:
                raise ValueError('conflicting response')
            return 'ALREADY_STORED'
        db.execute('INSERT INTO response VALUES(1,?,?,?)', target)
        if read_slot(db) != target:
            raise RuntimeError('response readback mismatch')
        db.commit()
        return 'STORED'
    finally:
        db.close()


def recover(path, *, expected_scope_sha256, expected_evidence_sha256):
    """Read-only byte recovery with independent current scope and evidence pins."""
    pin(expected_scope_sha256); pin(expected_evidence_sha256)
    db = connect(path, 'ro')
    try:
        db.execute('BEGIN')
        row = read_slot(db)
        if row is None or row[:2] != (expected_scope_sha256, expected_evidence_sha256):
            raise ValueError('missing or stale response')
        return validate(row[2], expected_scope_sha256, expected_evidence_sha256)
    finally:
        db.close()
