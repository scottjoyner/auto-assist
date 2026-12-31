"""MC-FLEET-003V: exact arithmetic and pinned historical evidence replay."""
import hashlib
import json
from pathlib import Path
import unittest

from measured_reuse_profile import validate
from test_measured_reuse_profile import fixture

PIN = '02a88af44e37e69ddb282c5f73ebeda017511b12df2b111d6ebdc4ad71952f8a'
FIXTURE = Path(__file__).with_name('fixtures') / 'mc003t-paired-competition.json'


def adjusted(values, median):
    report = fixture()
    pairs = [p for c in report['cases'] for p in c['pairs']]
    for pair, total in zip(pairs, values, strict=True):
        pair['results']['fresh'].update(execution_ns=total-3, total_ns=total)
    report['summary'].update(fresh_total_ns=sum(values), fresh_median_ns=median)
    return report


class PrecisionTests(unittest.TestCase):
    def raw(self, raw):
        return validate(raw, expected_sha256=hashlib.sha256(raw).hexdigest(),
                        retention_budget_bytes=80)

    def check(self, report):
        return self.raw(json.dumps(report).encode())

    def test_historical_replay(self):
        raw = FIXTURE.read_bytes()
        result = validate(raw, expected_sha256=PIN, retention_budget_bytes=16767798)
        self.assertEqual((result['fresh_total_ns'], result['reuse_total_ns'],
                          result['reuse_with_enrollment_ns'], result['lifecycle_saving_ns']),
                         (11868603380, 8558392067, 10252303874, 1616299506))
        self.assertEqual((result['fresh_median_ns'], result['reuse_median_ns'],
                          result['reuse_wins']), (1365804347.5, 1007676458.5, 7))
        self.assertTrue(result['retention_budget_met'])
        self.assertFalse(validate(raw, expected_sha256=PIN,
                                  retention_budget_bytes=16767797)['retention_budget_met'])
        self.assertIsNone(result['selected_strategy'])
        self.assertFalse(result['execution_authorized'])
        self.assertEqual(result['publication'], 'HOLD')

    def test_large_integral_median(self):
        n = 2**53 + 1
        result = self.check(adjusted([n]*8, n))
        self.assertEqual(result['fresh_median_ns'], n)
        self.assertIs(type(result['fresh_median_ns']), int)
        with self.assertRaisesRegex(ValueError, 'summary arithmetic'):
            self.check(adjusted([n]*8, float(n)))

    def test_exact_half_boundary(self):
        n = 2**52 - 1
        result = self.check(adjusted([n]*4 + [n+1]*4, n+0.5))
        self.assertEqual(result['fresh_median_ns'], n+0.5)
        n += 1
        with self.assertRaisesRegex(ValueError, 'median not exactly representable'):
            self.check(adjusted([n]*4 + [n+1]*4, n+0.5))

    def test_decimal_rounding_refused(self):
        raw = json.dumps(fixture()).replace('"fresh_median_ns": 10,',
                                            '"fresh_median_ns": 10.0000000000000001,').encode()
        with self.assertRaisesRegex(ValueError, 'summary arithmetic'):
            self.raw(raw)

    def test_integer_summary_type(self):
        report = fixture()
        report['summary']['fresh_total_ns'] = 80.0
        with self.assertRaisesRegex(ValueError, 'summary arithmetic'):
            self.check(report)

    def test_nonfinite_json(self):
        for value in ('NaN', 'Infinity', '-Infinity'):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'non-finite'):
                self.raw(json.dumps(fixture()).replace('"fresh_median_ns": 10,',
                                                       '"fresh_median_ns": '+value+',').encode())

    def test_aggregate_overflow(self):
        n = 2**60
        with self.assertRaisesRegex(ValueError, 'integer range'):
            self.check(adjusted([n]*8, n))
