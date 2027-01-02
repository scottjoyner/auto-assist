import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ranked_batch import artifact, build
from test_scene_rank import encode, pixels


def fixtures(root):
    return tuple((name,*encode(root,name,pixels(name))) for name in ('road','near','other','dark'))


class BatchTests(unittest.TestCase):
    def test_actual_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            items = fixtures(root)
            out = root/'out'
            receipt = build(items,out)
            self.assertEqual(receipt,json.loads((out/'receipt.json').read_text()))
            self.assertEqual((receipt['candidate_count'],receipt['render_count'],receipt['skipped_render_count']),(4,2,2))
            self.assertEqual(receipt['publication'],'HOLD')
            self.assertFalse(receipt['production_authorized'])
            names = {r['name'] for r in receipt['results']}
            self.assertIn('other',names)
            self.assertEqual(len(names & {'road','near'}),1)
            expected = {'receipt.json'}
            for result in receipt['results']:
                for name,spec in result['artifacts'].items():
                    expected.add(name)
                    self.assertEqual(artifact(out/name),spec)
            self.assertEqual({p.name for p in out.iterdir()},expected)
            with self.assertRaises(FileExistsError):
                build(items,out)

    def test_render_failure_no_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            items = fixtures(root)
            out = root/'out'
            with patch('ranked_batch.render',side_effect=RuntimeError('fixture failure')) as render:
                with self.assertRaisesRegex(RuntimeError,'fixture failure'):
                    build(items,out)
                self.assertEqual(render.call_count,1)
            self.assertEqual(list(out.iterdir()),[])

    def test_pin_and_no_candidate_refusal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dark = ('dark',*encode(root,'dark',pixels('dark')))
            for i,items in enumerate(((dark,), (('dark',dark[1],'0'*64),))):
                out = root/str(i)
                with self.assertRaises(ValueError):
                    build(items,out)
                self.assertEqual(list(out.iterdir()),[])
