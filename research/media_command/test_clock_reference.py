import unittest
from clock_reference import CoordinatorClock, MAX_TICK, restart_plan


class ClockTests(unittest.TestCase):
    def test_restart_expires_previous_claims(self):
        self.assertEqual(restart_plan(100, (120, 110)).advance_to, 120)

    def test_no_regression_on_expired_claims(self):
        self.assertEqual(restart_plan(100, (80,)).advance_to, 100)

    def test_empty_census(self):
        self.assertEqual(restart_plan(100, ()).advance_to, 100)

    def test_invalid_ticks(self):
        for value in (-1, True, 1.5, MAX_TICK + 1):
            with self.assertRaises(ValueError):
                restart_plan(0, (value,))

    def test_exhausted_clock(self):
        with self.assertRaises(OverflowError):
            restart_plan(0, (MAX_TICK,))

    def test_monotonic_elapsed_and_durable_readback(self):
        samples = iter((0, 500_000, 2_000_000, 3_000_000))
        written = []
        def persist(n):
            written.append(n)
            return n
        c = CoordinatorClock(restart_plan(100, (120,)), persist, lambda: next(samples))
        self.assertEqual([c.advance(), c.advance(), c.advance()], [120, 122, 123])
        self.assertEqual(written, [120, 120, 122, 123])

    def test_initial_readback_mismatch(self):
        with self.assertRaises(RuntimeError):
            CoordinatorClock(restart_plan(100, ()), lambda n: n - 1, lambda: 0)

    def test_persistence_failure_latches_hold(self):
        calls = []
        def persist(n):
            calls.append(n)
            if len(calls) > 1:
                raise OSError("fixture failure")
            return n
        c = CoordinatorClock(restart_plan(0, ()), persist, lambda: 0)
        with self.assertRaises(OSError):
            c.advance()
        with self.assertRaises(RuntimeError):
            c.advance()
        self.assertEqual(len(calls), 2)

    def test_monotonic_regression_latches_hold(self):
        samples = iter((10, 9))
        c = CoordinatorClock(restart_plan(0, ()), lambda n: n, lambda: next(samples))
        with self.assertRaises(RuntimeError):
            c.advance()
        with self.assertRaises(RuntimeError):
            c.advance()

    def test_runtime_overflow_latches_hold(self):
        samples = iter((0, 1_000_000))
        c = CoordinatorClock(restart_plan(MAX_TICK - 1, ()), lambda n: n, lambda: next(samples))
        with self.assertRaises(OverflowError):
            c.advance()
        with self.assertRaises(RuntimeError):
            c.advance()


if __name__ == "__main__":
    unittest.main()
