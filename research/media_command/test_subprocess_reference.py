import os
import sys
import unittest
from subprocess_reference import Outcome, Request, execute


@unittest.skipUnless(os.name == "posix", "POSIX reference")
class SubprocessTests(unittest.TestCase):
    def run_code(self, code, **kw):
        return execute(Request((sys.executable, "-I", "-c", code), **kw))

    def test_success_two_streams(self):
        r = self.run_code("import os; os.write(1,b'out'); os.write(2,b'err')")
        self.assertEqual((r.outcome, r.returncode, r.stdout, r.stderr),
                         (Outcome.OK, 0, b"out", b"err"))

    def test_nonzero(self):
        r = self.run_code("raise SystemExit(7)")
        self.assertEqual((r.outcome, r.returncode), (Outcome.EXIT_ERROR, 7))

    def test_timeout_reaped(self):
        r = self.run_code("import time; time.sleep(30)", timeout_s=0.2)
        self.assertEqual(r.outcome, Outcome.TIMEOUT)
        self.assertLess(r.returncode, 0)

    def test_combined_cap(self):
        r = self.run_code("import os; os.write(1,b'a'*32); os.write(2,b'b'*32)", max_output_bytes=40)
        self.assertEqual(r.outcome, Outcome.OUTPUT_LIMIT)
        self.assertEqual(len(r.stdout) + len(r.stderr), 40)
        self.assertIsNotNone(r.returncode)

    def test_exact_cap(self):
        r = self.run_code("print('abc',end='')", max_output_bytes=3)
        self.assertEqual((r.outcome, r.stdout), (Outcome.OK, b"abc"))

    def test_spawn_error(self):
        r = execute(Request(("/dev/null/not-an-executable",)))
        self.assertEqual((r.outcome, r.returncode), (Outcome.SPAWN_ERROR, None))

    def test_literal_argument(self):
        r = execute(Request((sys.executable, "-I", "-c", "import sys; print(sys.argv[1])", ";$(echo bad)")))
        self.assertEqual((r.outcome, r.stdout), (Outcome.OK, b";$(echo bad)\n"))

    def test_stdin_closed(self):
        r = self.run_code("import sys; print(len(sys.stdin.read()))")
        self.assertEqual((r.outcome, r.stdout), (Outcome.OK, b"0\n"))

    def test_closed_pipes_timeout(self):
        r = self.run_code("import os,time; os.close(1); os.close(2); time.sleep(30)", timeout_s=0.2)
        self.assertEqual(r.outcome, Outcome.TIMEOUT)
        self.assertLess(r.returncode, 0)

    def test_invalid_requests(self):
        for kwargs in ({"argv": ("relative",)}, {"timeout_s": True},
                       {"timeout_s": float("nan")}, {"max_output_bytes": 0},
                       {"max_output_bytes": 1048577}, {"argv": ("/x", "\0")}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                Request(**({"argv": (sys.executable,)} | kwargs))
