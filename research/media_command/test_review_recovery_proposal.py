import json
from pathlib import Path
import tempfile
import unittest

from review_bound_intent import BoundIntentJournal
from review_bound_observation import observe
from review_freshness import FreshJournal, MAX_TICK
from review_recovery_proposal import canonical, propose
from test_review_bound_observation import CTX, TARGET, receipt, digest


class ProposalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/'journal.db'
        self.j = BoundIntentJournal(self.path, lambda:100)
        self.addCleanup(self.j.close)
        self.j.register(CTX,TARGET,start=100,expiry=110)
        self.row = self.j._arm_bound('complete',CTX,TARGET,digest(receipt()))
        self.raw = self.read()

    def read(self):
        return observe(self.path, **dict(zip(('expected_epoch','expected_kind','expected_context',
            'expected_target','expected_request'),self.row,strict=True)))

    def plan(self, raw=None, **kw):
        raw = self.raw if raw is None else raw
        args = dict(expected_observation_sha256=digest(raw),external_floor=105,retained_expiries=(110,120))
        return json.loads(propose(raw, **(args|kw)))

    def test_floor_expires_retained_windows_without_writes(self):
        before = self.path.read_bytes()
        result = self.plan()
        self.assertEqual(result['proposed_floor'],120)
        self.assertEqual(result['retained_expiries'],[110,120])
        self.assertEqual(result,self.plan(retained_expiries=(120,110)))
        self.assertEqual((result['operation_outcome'],result['recovery'],result['publication']),
                         ('UNKNOWN','NOT_AUTHORIZED','HOLD'))
        self.assertEqual(before,self.path.read_bytes())
        self.assertEqual(self.j.binding(),self.row)

    def test_external_floor_cannot_regress(self):
        with self.assertRaisesRegex(ValueError,'regresses'):
            self.plan(external_floor=99)
        self.assertEqual(self.plan(external_floor=130)['proposed_floor'],130)

    def test_wrong_pin_and_changed_envelope(self):
        with self.assertRaisesRegex(ValueError,'pin mismatch'):
            self.plan(expected_observation_sha256='0'*64)
        obj = json.loads(self.raw)
        for change in (dict(recovery='AUTHORIZED'),dict(publication='OPEN'),dict(operation_outcome='COMMITTED')):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError,'envelope'):
                self.plan(canonical(obj|change))

    def test_census_bounds_and_clock_exhaustion(self):
        for expiries in ([110], (110,)*129, (True,),(-1,)):
            with self.subTest(expiries=expiries), self.assertRaises(ValueError):
                self.plan(retained_expiries=expiries)
        with self.assertRaises(OverflowError):
            self.plan(retained_expiries=(MAX_TICK,))

    def test_different_receipt_requires_investigation(self):
        other = receipt('REVIEW_REQUIRED')
        FreshJournal.complete(self.j,other,expected_receipt_sha256=digest(other))
        self.assertEqual(self.plan(self.read())['disposition'],'INVESTIGATE_CONFLICT')
        with self.assertRaisesRegex(RuntimeError,'HOLD'):
            self.j.complete(receipt(),expected_receipt_sha256=digest(receipt()))

    def test_matching_receipt_is_not_authority(self):
        FreshJournal.complete(self.j,receipt(),expected_receipt_sha256=digest(receipt()))
        result = self.plan(self.read())
        self.assertEqual(result['disposition'],'REVIEW_REQUIRED')
        self.assertEqual(result['recovery'],'NOT_AUTHORIZED')
        self.assertEqual(self.j.binding(),self.row)
