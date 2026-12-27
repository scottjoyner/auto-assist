import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import native_response_journal as j


def fixture(revision=1):
    tasks = [dict(role=r,task_sha256=j.digest(r.encode()),checks=['fixture']) for r in ('privacy','rights')]
    scope = dict(schema='mc-native-dispatch-response-scope-v1',tasks=tasks,
        review_scope=dict(review_sequence=revision), inventory_scope='DELIVERY_ONLY',
        metadata_scan='NOT_CHECKED',source_rights_census='NOT_CHECKED',human_approved=False,**j.GATES)
    raw = j.canonical(dict(schema='mc-native-dispatch-response-evidence-v1',scope=scope,
        scope_sha256=j.digest(j.canonical(scope)),checks=[dict(role=t['role'],task_sha256=t['task_sha256']) for t in tasks],
        human_approved=False,**j.GATES))
    return raw,dict(expected_scope_sha256=j.digest(j.canonical(scope)),expected_evidence_sha256=j.digest(raw))


class JournalTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/'review.sqlite3'
        j.initialize(self.path)
        self.raw,self.pins=fixture()

    def test_exact_restart_and_retry(self):
        self.assertEqual(j.store(self.path,self.raw,**self.pins),'STORED')
        before=self.path.read_bytes()
        self.assertEqual(j.recover(self.path,**self.pins),self.raw)
        self.assertEqual(j.store(self.path,self.raw,**self.pins),'ALREADY_STORED')
        self.assertEqual(self.path.read_bytes(),before)

    def test_empty_and_missing(self):
        with self.assertRaises(ValueError): j.recover(self.path,**self.pins)
        with self.assertRaises(ValueError): j.recover(self.path.with_suffix('.missing'),**self.pins)

    def test_exclusive_initialization(self):
        before=self.path.read_bytes()
        with self.assertRaises(FileExistsError): j.initialize(self.path)
        self.assertEqual(self.path.read_bytes(),before)

    def test_conflicting_revision(self):
        j.store(self.path,self.raw,**self.pins)
        raw,pins=fixture(2)
        with self.assertRaisesRegex(ValueError,'conflicting'): j.store(self.path,raw,**pins)
        with self.assertRaisesRegex(ValueError,'stale'): j.recover(self.path,**pins)
        self.assertEqual(j.recover(self.path,**self.pins),self.raw)

    def test_tampered_stored_bytes(self):
        j.store(self.path,self.raw,**self.pins)
        with sqlite3.connect(self.path) as db:
            db.execute('UPDATE response SET body=?',(self.raw+b' ',))
        with self.assertRaisesRegex(ValueError,'pin mismatch'): j.recover(self.path,**self.pins)

    def test_rehashed_scope_mutation_and_task_substitution(self):
        for change in (dict(publication='OPEN'),dict(human_approved=True),dict(checks=[])):
            raw=j.canonical(json.loads(self.raw)|change)
            with self.assertRaises(ValueError): j.store(self.path,raw,**(self.pins|dict(expected_evidence_sha256=j.digest(raw))))
        obj=json.loads(self.raw); obj['checks'][0]['task_sha256']='0'*64; raw=j.canonical(obj)
        with self.assertRaisesRegex(ValueError,'task mismatch'):
            j.store(self.path,raw,**(self.pins|dict(expected_evidence_sha256=j.digest(raw))))
        with self.assertRaises(ValueError): j.recover(self.path,**self.pins)

    def test_failed_readback_rolls_back(self):
        with patch.object(j,'read_slot',side_effect=[None,None]):
            with self.assertRaisesRegex(RuntimeError,'readback'): j.store(self.path,self.raw,**self.pins)
        with self.assertRaises(ValueError): j.recover(self.path,**self.pins)
        self.assertEqual(j.store(self.path,self.raw,**self.pins),'STORED')

    def test_wrong_pin_and_bounds_before_connect(self):
        with patch.object(j,'connect',side_effect=AssertionError('unexpected database open')):
            for raw,pins in ((self.raw,self.pins|dict(expected_scope_sha256='0'*64)),
                             (b'x'*(j.MAX_EVIDENCE+1),self.pins)):
                with self.assertRaises(ValueError): j.store(self.path,raw,**pins)

    def test_writer_lock_no_overwrite(self):
        db=sqlite3.connect(self.path,isolation_level=None)
        self.addCleanup(db.close)
        db.execute('BEGIN IMMEDIATE')
        with self.assertRaises(sqlite3.OperationalError): j.store(self.path,self.raw,**self.pins)
        db.rollback()
        self.assertEqual(j.store(self.path,self.raw,**self.pins),'STORED')
