"""Bounded native wire frame qualification, synthetic input only."""
import subprocess
import unittest
import test_measured_reuse_native as native
from test_measured_reuse_native import FRESH, REUSE, ENROLL, RETAIN


class FrameTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        native.NativeArithmeticTests.setUpClass.__func__(cls)

    def run_frame(self, frame):
        return subprocess.run([str(self.binary)], input=frame, capture_output=True, timeout=2)

    def test_exact_frame_limit(self):
        valid = ' '.join(map(str, FRESH+REUSE+ENROLL+RETAIN+[16767798])).encode()
        pad = b' ' * (1024-len(valid))
        for frame in (pad+valid, valid+pad):
            self.assertEqual(self.run_frame(frame).returncode, 0)
        for frame in (pad+b' '+valid, valid+pad+b' '):
            result = self.run_frame(frame)
            self.assertEqual((result.returncode, result.stdout), (2, b''))

    def test_oversize_and_invalid_frames(self):
        valid = b' '.join([b'1']*25)
        frames = [b' '*1000000+valid, valid+b' '*1000000, b'9'*1000000,
                  valid+b'\x00', b'1\x0b'+b' '.join([b'1']*24),
                  b'1\xff '+b' '.join([b'1']*24)]
        for frame in frames:
            with self.subTest(size=len(frame)):
                result = self.run_frame(frame)
                self.assertEqual((result.returncode, result.stdout), (2, b''))

    def test_allowed_delimiters(self):
        for delim in (b' ', b'\t', b'\r', b'\n', b'\r\n'):
            result = self.run_frame(delim.join([b'1']*25))
            self.assertEqual(result.returncode, 0)
