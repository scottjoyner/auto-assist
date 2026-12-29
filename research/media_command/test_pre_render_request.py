from dataclasses import replace
import hashlib
import os
import sys
import unittest
from unittest.mock import patch

from pre_render_request import execute_admitted, request_id
from subprocess_reference import Outcome, Request


@unittest.skipUnless(os.name == 'posix', 'POSIX reference')
class AdmissionTests(unittest.TestCase):
    def setUp(self):
        self.request = Request((sys.executable, '-I', '-c',
            "import sys; sys.stdout.buffer.write(b'P5\\n2 2\\n255\\n'+bytes.fromhex(sys.argv[1]))",
            '00017fff'), 5, 15)
        self.pin = request_id(self.request)

    def test_actual_synthetic_media(self):
        r = execute_admitted(self.request, expected_request_id=self.pin)
        self.assertEqual((r.outcome, r.returncode, r.stdout, r.stderr),
                         (Outcome.OK, 0, b'P5\n2 2\n255\n\x00\x01\x7f\xff', b''))
        self.assertEqual(request_id(self.request), self.pin)

    def test_pin_binds_argv_and_budgets_before_spawn(self):
        for changed in (replace(self.request, argv=self.request.argv[:-1]+('00017ffe',)),
                        replace(self.request, timeout_s=4),
                        replace(self.request, max_output_bytes=16),
                        replace(self.request, argv=self.request.argv+('',))):
            self.assertNotEqual(request_id(changed), self.pin)
            with patch('pre_render_request.execute') as run:
                with self.assertRaisesRegex(ValueError, 'pin mismatch'):
                    execute_admitted(changed, expected_request_id=self.pin)
                run.assert_not_called()

    def test_independent_canonical_identity(self):
        r = Request(('/bin/example', 'a', 'b'), 1, 10)
        expected = hashlib.sha256(b'mc-render-request-v1\0'+
            b'{"argv":["/bin/example","a","b"],"max_output_bytes":10,"timeout_hex":"0x1.0000000000000p+0"}').hexdigest()
        self.assertEqual(request_id(r), expected)
        self.assertEqual(request_id(replace(r, timeout_s=1.0)), expected)
        self.assertNotEqual(request_id(replace(r, argv=('/bin/example', 'a b'))), expected)

    def test_invalid_pin_no_spawn(self):
        with patch('pre_render_request.execute') as run:
            for pin in (None, self.pin.upper(), '0'*64, self.pin+'\n', self.pin.encode()):
                with self.assertRaises(ValueError):
                    execute_admitted(self.request, expected_request_id=pin)
            run.assert_not_called()

    def test_actual_output_limit(self):
        r = replace(self.request, max_output_bytes=14)
        result = execute_admitted(r, expected_request_id=request_id(r))
        self.assertEqual((result.outcome, len(result.stdout)+len(result.stderr)),
                         (Outcome.OUTPUT_LIMIT, 14))

    def test_actual_timeout(self):
        r = Request((sys.executable, '-I', '-c', 'import time; time.sleep(30)'), .2, 10)
        result = execute_admitted(r, expected_request_id=request_id(r))
        self.assertEqual(result.outcome, Outcome.TIMEOUT)
        self.assertLess(result.returncode, 0)

    def test_request_bounds(self):
        for r in (object(), Request(('/bin/x',)+('',)*64),
                  Request(('/bin/x', 'a'*65536)), Request(('/bin/x', 'é'*32768)),
                  Request(('/bin/x', '\ud800'))):
            with self.subTest(kind=type(r).__name__), self.assertRaises(ValueError):
                request_id(r)
