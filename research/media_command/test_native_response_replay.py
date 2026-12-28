import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

import native_response_journal as j
from native_response_replay import recover_authenticated
from review_gate_evidence import Attestation, sign


def fixture(verdicts=('FIXTURE_CLEAR', 'FIXTURE_CLEAR')):
    issuers = ('fixture-privacy', 'fixture-rights')
    keys = (b'p'*32, b'r'*32)
    review = dict(schema='mc-native-delivery-gate-scope-v1', review_sequence=1,
        review_head_sha256=j.digest(b'head-1'), editorial_decision='NEEDS_CHANGES',
        **{field: j.digest(field.encode()) for field in ('candidate_id', 'master_sha256',
        'parent_manifest_sha256', 'delivery_manifest_sha256', 'package_sha256', 'snapshot_sha256')}, **j.GATES)
    tasks = [dict(role=r, task_sha256=j.digest(r.encode()), checks=['fixture']) for r in ('privacy','rights')]
    scope = dict(schema='mc-native-dispatch-response-scope-v1', review_scope=review,
        review_scope_sha256=j.digest(j.canonical(review)), dispatch_sha256=j.digest(b'dispatch'),
        tasks=tasks, assets=[dict(role=r, sha256=j.digest(r.encode())) for r in
            ('lossless-master','delivery-video','delivery-captions','delivery-manifest')],
        inventory_scope='DELIVERY_ONLY', metadata_scan='NOT_CHECKED', source_rights_census='NOT_CHECKED',
        human_approved=False, **j.GATES)
    scope_pin = j.digest(j.canonical(scope))
    rows, submissions = [], []
    for task, issuer, key, verdict in zip(tasks, issuers, keys, verdicts, strict=True):
        role = task['role']; doc = ('synthetic '+role).encode()
        att = Attestation(role, issuer, 'offline-fixture', scope_pin, j.digest(doc), verdict)
        sig = sign(att, key)
        submissions.append((att, sig, doc))
        rows.append(dict(role=role, issuer=issuer, attestation_sha256=j.digest(att.canonical()),
            evidence_sha256=j.digest(doc), signature_sha256=j.digest(sig), fixture_verdict=verdict,
            task_sha256=task['task_sha256']))
    raw = j.canonical(dict(schema='mc-native-dispatch-response-evidence-v1', scope=scope,
        scope_sha256=scope_pin, context='offline-fixture', checks=rows,
        fixture_disposition='FIXTURE_CLEAR' if verdicts == ('FIXTURE_CLEAR',)*2 else 'REVIEW_REQUIRED',
        human_approved=False, **j.GATES))
    params = dict(expected_head_sequence=1, expected_head_sha256=review['review_head_sha256'],
        expected_scope_sha256=scope_pin, expected_evidence_sha256=j.digest(raw),
        expected_context='offline-fixture', expected_issuers=issuers,
        expected_attestation_sha256=tuple(r['attestation_sha256'] for r in rows),
        key_for_reviewer=Mock(side_effect=lambda role, issuer: keys[('privacy','rights').index(role)]))
    return raw, tuple(submissions), params


class ReplayTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/'response.sqlite3'
        self.raw, self.submissions, self.params = fixture()
        self.store(self.raw)

    def store(self, raw):
        j.initialize(self.path)
        obj = json.loads(raw)
        j.store(self.path, raw, expected_scope_sha256=obj['scope_sha256'], expected_evidence_sha256=j.digest(raw))

    def check(self, submissions=None, **kw):
        return recover_authenticated(self.path, self.submissions if submissions is None else submissions,
                                     **(self.params | kw))

    def test_exact_read_only_reauthentication(self):
        before = self.path.read_bytes()
        self.assertEqual(self.check(), self.raw)
        self.assertEqual(self.params['key_for_reviewer'].call_count, 2)
        self.assertEqual(self.path.read_bytes(), before)

    def test_stale_head_even_with_old_valid_pins(self):
        for kw in (dict(expected_head_sequence=2), dict(expected_head_sha256=j.digest(b'head-2')),
                   dict(expected_head_sequence=True), dict(expected_head_sequence=129)):
            with self.subTest(kw=kw), self.assertRaises(ValueError): self.check(**kw)
        self.params['key_for_reviewer'].assert_not_called()

    def test_wrong_independent_pins(self):
        for field in ('expected_scope_sha256','expected_evidence_sha256','expected_head_sha256'):
            with self.subTest(field=field), self.assertRaises(ValueError): self.check(**{field:'0'*64})
        self.params['key_for_reviewer'].assert_not_called()

    def test_substituted_documents_signatures_roles(self):
        a,b = self.submissions
        for rows in ((b,a), (a,(b[0],bytes(32),b[2])), (a,(b[0],b[1],b[2]+b'x'))):
            with self.assertRaises(ValueError): self.check(submissions=rows)

    def test_wrong_policy(self):
        for kw in (dict(expected_context='other'), dict(expected_issuers=('fixture-privacy',)*2),
                   dict(expected_attestation_sha256=('0'*64,)*2), dict(key_for_reviewer=lambda *_: bytes(32))):
            with self.assertRaises(ValueError): self.check(**kw)

    def test_rehashed_forged_verdict_still_refused(self):
        obj = json.loads(self.raw); obj['fixture_disposition'] = 'REVIEW_REQUIRED'
        raw = j.canonical(obj); self.path = self.path.with_name('altered.sqlite3'); self.store(raw)
        with self.assertRaisesRegex(ValueError,'replay mismatch'):
            self.check(expected_evidence_sha256=j.digest(raw))

    def test_inconsistent_nested_scope_hash_refused(self):
        obj = json.loads(self.raw); obj['scope']['review_scope_sha256'] = '0'*64
        obj['scope_sha256'] = j.digest(j.canonical(obj['scope']))
        raw = j.canonical(obj); self.path = self.path.with_name('altered.sqlite3'); self.store(raw)
        with self.assertRaisesRegex(ValueError,'digest mismatch'):
            self.check(expected_scope_sha256=obj['scope_sha256'], expected_evidence_sha256=j.digest(raw))
        self.params['key_for_reviewer'].assert_not_called()

    def test_blocked_and_inconclusive_remain_hold(self):
        for verdict in ('BLOCKED','INCONCLUSIVE'):
            raw, rows, params = fixture(('FIXTURE_CLEAR',verdict))
            self.path = self.path.with_name(verdict+'.sqlite3'); self.store(raw)
            result = json.loads(recover_authenticated(self.path, rows, **params))
            self.assertEqual(result['fixture_disposition'],'REVIEW_REQUIRED')
            self.assertEqual({k:result[k] for k in j.GATES},j.GATES)
            self.assertIs(result['human_approved'],False)
