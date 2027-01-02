import json
import os
from pathlib import Path
import tempfile
import unittest
from multi_edit import artifact, build, plan, read_source, SOURCE_PIN, EDITS


class MultiEditTests(unittest.TestCase):
    def test_plan_refusals(self):
        for edits in ((EDITS[0],EDITS[0]),(('early',0,72),('late',1,73)),
                      (('early',False,72),EDITS[1]),(('early',0,71),EDITS[1]),
                      (('early',0,72),('other',72,144)),(EDITS[0],)):
            with self.subTest(edits=edits), self.assertRaises(ValueError):
                plan(edits)

    def test_wrong_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)/'wrong.mp4'
            p.write_bytes(b'not media')
            out = Path(tmp)/'new'
            with self.assertRaises(ValueError):
                build(p,out)
            self.assertFalse(out.exists())

    def test_production(self):
        source = Path(os.environ['MC_SYNTHETIC_MP4'])
        before = read_source(source)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)/'new'
            receipt = build(source,out)
            self.assertEqual(receipt,json.loads((out/'receipt.json').read_text()))
            self.assertEqual(receipt['source_sha256'],SOURCE_PIN)
            self.assertEqual(read_source(source),before)
            self.assertEqual(receipt['publication'],'HOLD')
            self.assertFalse(receipt['production_authorized'])
            self.assertEqual(len({r['decoded_sha256'] for r in receipt['edits']}),2)
            for r in receipt['edits']:
                self.assertEqual(r['frames'],72)
                self.assertEqual(len(r['artifacts']),3)
                for name, expected in r['artifacts'].items():
                    self.assertEqual(artifact(out/name),expected)
            with self.assertRaises(FileExistsError):
                build(source,out)
            self.assertEqual(receipt,json.loads((out/'receipt.json').read_text()))
