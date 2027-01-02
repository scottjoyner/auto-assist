import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from short_factory import build, frame, digest, W, H


class ShortFactoryTests(unittest.TestCase):
    def test_original_motion(self):
        self.assertEqual(len(frame(0)), W*H*3)
        self.assertEqual(frame(0), frame(0))
        self.assertNotEqual(frame(0), frame(1))

    def test_existing_directory_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp)/'marker'
            marker.write_bytes(b'preserve')
            with self.assertRaises(FileExistsError):
                build(tmp)
            self.assertEqual(marker.read_bytes(), b'preserve')

    def test_production_fixture(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)/'new'
            r = build(out)
            self.assertEqual(r, json.loads((out/'receipt.json').read_text()))
            self.assertEqual(r['source_sha256'], '8a0855937e99ae9cdd04de942a744372100baa76630611c27cafbbc6d71dbb8d')
            self.assertEqual(r['source_sha256'], digest(out/'source.rgb'))
            self.assertEqual((r['frames'],r['width'],r['height'],r['decode']), (144,1080,1920,'PASS'))
            self.assertFalse(r['production_authorized'])
            self.assertEqual(r['publication'], 'HOLD')
            self.assertEqual(set(r['artifacts']), {'short.mp4','short.srt','thumbnail.jpg'})
            for name, spec in r['artifacts'].items():
                self.assertEqual(spec, dict(sha256=digest(out/name),bytes=(out/name).stat().st_size))
            self.assertIn('00:00:06,000', (out/'short.srt').read_text())
