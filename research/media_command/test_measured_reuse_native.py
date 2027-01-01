"""Local C++17 arithmetic parity; no authentication or execution admission."""
import json
from pathlib import Path
import random
import subprocess
import tempfile
import unittest

FRESH = [1363045918, 1368562777, 2945058520, 1418487281, 1432491666, 1076064489, 1140558353, 1124334376]
REUSE = [1059462989, 1420386238, 1057745213, 1262117407, 925572285, 957607704, 938409428, 937090803]
ENROLL = [545177646, 379594930, 350594702, 418544529]
RETAIN = [4239484, 4234752, 4054044, 4239518]


class NativeArithmeticTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.binary = Path(cls.tmp.name) / 'arithmetic'
        subprocess.run(['c++', '-std=c++17', '-O2', '-Wall', '-Wextra', '-Werror',
                        str(Path(__file__).with_name('measured_reuse_native.cpp')),
                        '-o', str(cls.binary)], check=True, timeout=30)

    def run_native(self, values):
        return subprocess.run([str(self.binary)], input=' '.join(map(str, values)),
                              text=True, capture_output=True, timeout=2)

    def check(self, f, r, e, b, budget):
        result = self.run_native(f+r+e+b+[budget])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), dict(
            fresh_total_ns=sum(f), reuse_total_ns=sum(r), enrollment_total_ns=sum(e),
            retained_bytes=sum(b), fresh_median_twice_ns=sum(sorted(f)[3:5]),
            reuse_median_twice_ns=sum(sorted(r)[3:5]), reuse_wins=sum(x<y for x,y in zip(r,f)),
            reuse_with_enrollment_ns=sum(r)+sum(e), gross_saving_ns=sum(f)-sum(r),
            lifecycle_saving_ns=sum(f)-sum(r)-sum(e), retention_budget_met=sum(b)<=budget,
            selected_strategy=None, execution_authorized=False, promotion_authorized=False,
            publication='HOLD'))

    def test_historical_extracted_vector(self):
        for budget in (16767797, 16767798):
            self.check(FRESH, REUSE, ENROLL, RETAIN, budget)

    def test_large_half_and_integer(self):
        n = 2**53 + 1
        self.check([n]*4+[n+1]*4, [n]*8, [0]*4, [1]*4, 4)

    def test_signed_savings_and_maximum(self):
        m = 2**63-1
        self.check([1]*8, [m-7]*1+[1]*7, [0]*4, [m-3,1,1,1], m)
        self.check([m-7]+[1]*7, [1]*8, [0]*4, [1]*4, 0)

    def test_random_parity(self):
        rng = random.Random(327)
        for _ in range(64):
            f = [rng.randrange(1, 2**56) for _ in range(8)]
            r = [rng.randrange(1, 2**56) for _ in range(8)]
            e = [rng.randrange(2**56) for _ in range(4)]
            b = [rng.randrange(1, 2**56) for _ in range(4)]
            self.check(f, r, e, b, rng.randrange(2**59))

    def test_refusals(self):
        valid = FRESH+REUSE+ENROLL+RETAIN+[16767798]
        cases = [valid[:-1], valid+[1], [0]+valid[1:], valid[:20]+[0]+valid[21:],
                 [-1]+valid[1:], ['01']+valid[1:], ['1.5']+valid[1:],
                 ['+1']+valid[1:], [2**63]+valid[1:], [2**63-1]+valid[1:],
                 valid[:8]+[2**63-8]+[1]*7+valid[16:], valid[:20]+[2**63-1]+valid[21:]]
        for i, values in enumerate(cases):
            with self.subTest(i=i):
                result = self.run_native(values)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, '')
