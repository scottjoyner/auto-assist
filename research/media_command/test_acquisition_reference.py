import hashlib
import io
import struct
import unittest
import wave

from acquisition_reference import decode_acquisition, HEADER
from handoff_reference import Source
from wav_fixture import Plan


def wav(pcm):
    out = io.BytesIO()
    with wave.open(out, 'wb') as w:
        w.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
        w.writeframes(pcm)
    return out.getvalue()


def frame(code, source):
    sha = hashlib.sha256(source).digest()
    return b'MC-ACQUIRE-V1\x00' + code + struct.pack('>I', len(source)) + sha + source, sha.hex()


class AcquisitionTests(unittest.TestCase):
    def decode(self, code, source):
        data, pin = frame(code, source)
        return decode_acquisition(data, expected_sha256=pin)

    def test_wav_and_pgm_plans(self):
        pcm = b'\x00\x80\xff\x7f'
        p = Source(2, 2, b'\x00\x01\xfe\xff')
        for code, source, expected in [(b'W', wav(pcm), Plan(pcm)), (b'P', p.pgm(), p)]:
            result = self.decode(code, source)
            self.assertEqual(result.plan, expected)
            self.assertEqual(result.source_sha256, hashlib.sha256(source).hexdigest())

    def test_tamper_length_digest_and_version(self):
        data, pin = frame(b'W', wav(b'\x00\x00'))
        for i in (0, HEADER-33, HEADER-1, len(data)-1):
            changed = bytearray(data)
            changed[i] ^= 1
            with self.subTest(i=i), self.assertRaises(ValueError):
                decode_acquisition(bytes(changed), expected_sha256=pin)
        for bad in (data[:-1], data+b'x', bytearray(data), b'x'*5000):
            with self.assertRaises(ValueError):
                decode_acquisition(bad, expected_sha256=pin)

    def test_external_pin_required(self):
        data, pin = frame(b'P', Source(1, 1, b'x').pgm())
        for bad in (None, pin.upper(), '0'*64):
            with self.assertRaises(ValueError):
                decode_acquisition(data, expected_sha256=bad)

    def test_valid_digest_wrong_format(self):
        source = bytearray(wav(b'\x00\x00'))
        struct.pack_into('<I', source, 24, 16000)
        for code, bad in [(b'W', bytes(source)), (b'P', b'P5\n01 1\n255\nx'),
                          (b'P', b'P5\n2 1\n255\nx'), (b'X', bytes(source))]:
            with self.subTest(code=code, bad=bad), self.assertRaises(ValueError):
                self.decode(code, bad)

    def test_maximum_sources_and_identity(self):
        pcm = bytes(range(256))*16
        self.assertEqual(self.decode(b'W', wav(pcm)).plan, Plan(pcm))
        p = Source(32, 32, bytes(range(256))*4)
        self.assertEqual(self.decode(b'P', p.pgm()).plan, p)
        self.assertNotEqual(self.decode(b'P', p.pgm()).plan.job(),
                            self.decode(b'P', Source(16, 64, p.pixels).pgm()).plan.job())
