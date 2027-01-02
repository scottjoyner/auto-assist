import hashlib
from pathlib import Path
import subprocess
import tempfile
import unittest
from scene_rank import inspect, rank, FRAME


def pixels(kind):
    raw = bytearray()
    for t in range(3):
        for y in range(16):
            for x in range(16):
                v = 50 if (x//4+t)%2 else 190
                if kind == 'near': v += 4
                if kind == 'other': v = 50 if (y//4+x//4)%2 else 190
                if kind == 'dark': v = 3
                raw.extend([v,v,v])
    return bytes(raw)


def encode(root, name, raw):
    path = root/(name+'.mp4')
    subprocess.run(['ffmpeg','-v','error','-nostdin','-n','-f','rawvideo',
        '-pix_fmt','rgb24','-s','16x16','-r','1','-i','-','-c:v','libx264',
        '-threads','1','-pix_fmt','yuv420p',str(path)],input=raw,
        check=True,capture_output=True,timeout=20)
    return path, hashlib.sha256(path.read_bytes()).hexdigest()


class SceneTests(unittest.TestCase):
    def test_actual_encoded_scenes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            items = []
            for name in ('road','near','other','dark'):
                path,pin = encode(root,name,pixels(name))
                items.append(inspect(name,path,pin))
                self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(),pin)
            result = rank(items)
            self.assertEqual(result,rank(items[::-1]))
            decisions = {r['name']:r['decision'] for r in result['decisions']}
            self.assertEqual(decisions['other'],'SELECTED')
            self.assertEqual(decisions['dark'],'LOW_QUALITY')
            self.assertEqual({decisions['near'],decisions['road']},{'SELECTED','NEAR_DUPLICATE'})
            self.assertEqual(result['publication'],'HOLD')
            self.assertFalse(result['production_authorized'])

    def test_invalid_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            path,pin = encode(Path(tmp),'short',pixels('road')[:FRAME])
            for name,digest in (('bad/name',pin),('short','0'*64),('short',pin)):
                with self.subTest(name=name,digest=digest),self.assertRaises(ValueError):
                    inspect(name,path,digest)
        item = ('road','0'*64,pixels('road'))
        for items in ([],[item]*2,[('bad','0'*64,b'')], [item]*17):
            with self.subTest(count=len(items)),self.assertRaises(ValueError):
                rank(items)

    def test_threshold_and_stable_tie(self):
        raw = pixels('road')
        for delta, expected in ((12,'NEAR_DUPLICATE'),(13,'SELECTED')):
            other = bytes(v+delta for v in raw)
            result = rank([('b','1'*64,other),('a','0'*64,raw)])
            self.assertEqual(result['decisions'][0]['name'],'a')
            self.assertEqual(result['decisions'][1]['decision'],expected)
