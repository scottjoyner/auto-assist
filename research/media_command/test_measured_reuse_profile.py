import copy
import hashlib
import json
import unittest
from measured_reuse_profile import validate


def pin(value):
    return hashlib.sha256(str(value).encode()).hexdigest()


def fixture():
    cases = []
    for i in range(4):
        pairs = []
        for j in range(2):
            rows = {}
            for strategy, duration, encodes in [('fresh', 10, 1), ('reuse', 5, 0)]:
                rows[strategy] = dict(claim_ns=1, execution_ns=duration-3,
                                      settlement_ns=1, recovery_ns=1, total_ns=duration,
                                      encoder_invocations=encodes, database_sha256=pin(i),
                                      result_sha256=pin(('result', i)))
            order = ['fresh', 'reuse'] if (i+j)%2 == 0 else ['reuse', 'fresh']
            pairs.append(dict(repetition=j, order=order, results=rows))
        case = {k: pin((k, i)) for k in ('source_sha256', 'intent_sha256',
                'artifact_sha256', 'manifest_sha256', 'prior_db_sha256')}
        cases.append(dict(case, source_index=i, pairs=pairs, enrollment_ns=3, retained_bytes=20))
    return dict(schema='mc-native-render-paired-competition-v1', cases=cases,
                source_archive_manifest_sha256=pin('archive'), fixture_only=True,
                publication='HOLD', execution_authorized=False, promotion_authorized=False,
                summary=dict(pairs=8, fresh_total_ns=80, reuse_total_ns=40,
                             fresh_median_ns=10, reuse_median_ns=5, reuse_wins=8,
                             enrollment_total_ns=12, retained_bytes=80,
                             fresh_encodes=8, reuse_encodes=0))


class ProfileTests(unittest.TestCase):
    def check(self, report, budget=80):
        raw = json.dumps(report).encode()
        return validate(raw, expected_sha256=hashlib.sha256(raw).hexdigest(),
                        retention_budget_bytes=budget)

    def test_exact_accounting(self):
        result = self.check(fixture())
        self.assertEqual((result['gross_saving_ns'], result['lifecycle_saving_ns']), (40, 28))
        self.assertEqual(result['reuse_with_enrollment_ns'], 52)
        self.assertTrue(result['retention_budget_met'])
        self.assertIsNone(result['selected_strategy'])
        self.assertFalse(result['execution_authorized'])
        self.assertFalse(result['promotion_authorized'])
        self.assertEqual(result['publication'], 'HOLD')

    def test_budget_exclusion(self):
        self.assertFalse(self.check(fixture(), 79)['retention_budget_met'])
        self.assertIsNone(self.check(fixture(), 79)['selected_strategy'])

    def test_wrong_pin(self):
        with self.assertRaises(ValueError):
            validate(b'{}', expected_sha256='0'*64, retention_budget_bytes=80)

    def test_duplicate_json(self):
        raw = b'{"schema":1,"schema":2}'
        with self.assertRaisesRegex(ValueError, 'duplicate JSON key'):
            validate(raw, expected_sha256=hashlib.sha256(raw).hexdigest(), retention_budget_bytes=80)

    def test_invalid_controls(self):
        mutations = [
            lambda r: r.update(execution_authorized=True),
            lambda r: r.update(promotion_authorized=True),
            lambda r: r.update(fixture_only=1),
            lambda r: r.update(publication='READY'),
            lambda r: r['cases'].pop(),
            lambda r: r['cases'][1].update(source_sha256=r['cases'][0]['source_sha256']),
            lambda r: r['cases'][0]['pairs'].pop(),
            lambda r: r['cases'][0]['pairs'][0]['order'].reverse(),
            lambda r: r['cases'][0]['pairs'][0].update(repetition=False),
            lambda r: r['cases'][0]['pairs'][0]['results']['reuse'].update(result_sha256=pin('bad')),
            lambda r: r['cases'][0]['pairs'][0]['results']['reuse'].update(encoder_invocations=1),
            lambda r: r['cases'][0]['pairs'][0]['results']['reuse'].update(total_ns=6),
            lambda r: r['cases'][0]['pairs'][0]['results']['fresh'].update(claim_ns=-1),
            lambda r: r['cases'][0].update(retained_bytes=0),
            lambda r: r['summary'].update(reuse_total_ns=41),
            lambda r: r['summary'].update(pairs=True),
            lambda r: r['cases'][0].update(prior_db_sha256='invalid'),
        ]
        for i, mutate in enumerate(mutations):
            with self.subTest(i=i):
                report = fixture()
                mutate(report)
                with self.assertRaises(ValueError):
                    self.check(report)

    def test_invalid_budget(self):
        for budget in (-1, True, 2**63):
            with self.subTest(budget=budget), self.assertRaises(ValueError):
                self.check(fixture(), budget)
