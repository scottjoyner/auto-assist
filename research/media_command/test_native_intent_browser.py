"""Independent Python wire oracle; Node Web Crypto exercises browser adapter."""
import hashlib
import json
from pathlib import Path
import subprocess
import unittest

ROOT = Path(__file__).resolve().parent
MIB = 1048576


def fixture(profile='portrait-1080p', frames=1, work=None):
    w, h = (1080, 1920) if profile == 'portrait-1080p' else (1920, 1080)
    raw = w*h*3//2*frames
    scratch = 2*raw + raw//frames + 16*MIB
    return dict(schema='mc-native-prerender-intent-v1', scope='SYNTHETIC_FIXTURE_ONLY',
        recipe='mc-native-lossless-h264-crf0-cpu1-v1', renderer_git_blob='715af42926ba966bcf6dc0b559fbf2f579efb89c',
        source_sha256=hashlib.sha256(b'original synthetic fixture label').hexdigest(), source_bytes=raw,
        profile=profile, width=w, height=h, frames=frames, fps=30, pixel_format='yuv420p',
        output_codec='h264', audio='NONE', threads=1, work_bytes=scratch if work is None else work,
        planned_scratch=scratch, max_output_bytes=16*MIB, publication='HOLD', privacy='PENDING',
        rights='UNVERIFIED', human_approved=False)


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(',', ':')).encode('ascii')


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


class BrowserIntentTests(unittest.TestCase):
    def inspect(self, raw, pin=None, snapshot=False):
        # No network, no shell, fixed test program; raw bytes conveyed over stdin.
        program = """import {inspectNativeIntent} from './native_intent_browser.mjs';
let s=''; for await (const c of process.stdin) s+=c;
const i=JSON.parse(s), bytes=new Uint8Array(Buffer.from(i.hex,'hex'));
try { const p=inspectNativeIntent(bytes,i.pin); if(i.snapshot) bytes.fill(0);
const result=await p; console.log(JSON.stringify({result,frozen:Object.isFrozen(result)})); }
catch(e) { console.log(JSON.stringify({refused:true})); }"""
        r = subprocess.run(['node','--input-type=module','-e',program], cwd=ROOT,
            input=json.dumps(dict(hex=raw.hex(),pin=sha(raw) if pin is None else pin,snapshot=snapshot)),
            text=True,capture_output=True,timeout=5,check=True)
        self.assertEqual(r.stderr,'')
        return json.loads(r.stdout)

    def test_cross_runtime_identity_and_bounds(self):
        for profile in ('portrait-1080p','landscape-1080p'):
            for frames in (1, 15, 30):
                for work in (None, 208*MIB):
                    with self.subTest(profile=profile,frames=frames,work=work):
                        f=fixture(profile,frames,work); raw=canonical(f)
                        got=self.inspect(raw)
                        expected=dict(f,intent_sha256=sha(raw),job=sha(b'MC-NATIVE-PRERENDER-INTENT-V1\0'+raw),
                            duration_numerator=frames,duration_denominator=30,inspection_only=True)
                        self.assertEqual(got,dict(result=expected,frozen=True))

    def test_rehashed_invalid_semantics(self):
        f=fixture()
        for k,v in dict(schema='v2',scope='PRODUCTION',recipe='other',renderer_git_blob='0'*40,
            source_sha256='A'*64,source_bytes=1,profile='other',width=1920,height=1080,frames=31,
            fps=60,pixel_format='rgba',output_codec='av1',audio='AAC',threads=2,
            work_bytes=f['planned_scratch']-1,planned_scratch=0,max_output_bytes=1,
            publication='OPEN',privacy='PASS',rights='APPROVED',human_approved=True).items():
            with self.subTest(field=k): self.assertEqual(self.inspect(canonical(f|{k:v})),{'refused':True})
        self.assertEqual(self.inspect(canonical(f|{'work_bytes':208*MIB+1})),{'refused':True})
        self.assertEqual(self.inspect(canonical(f|{'extra':1})),{'refused':True})
        self.assertEqual(self.inspect(canonical({k:v for k,v in f.items() if k!='privacy'})),{'refused':True})

    def test_noncanonical_and_size_refusal(self):
        raw=canonical(fixture())
        for value in (b'',b' '*4097, b'\xef\xbb\xbf'+raw,raw+b'\n',raw[:-1]+b',"width":1080}',
                      raw.replace(b'"frames":1',b'"frames":1.0'),b'\xff',b'[]',b'null'):
            with self.subTest(value=value[:32]): self.assertEqual(self.inspect(value),{'refused':True})

    def test_pin_mismatch_and_snapshot(self):
        raw=canonical(fixture())
        for pin in ('0'*64,sha(raw).upper(),sha(raw)+'\n',42):
            with self.subTest(pin=pin): self.assertEqual(self.inspect(raw,pin),{'refused':True})
        self.assertEqual(self.inspect(raw,snapshot=True),self.inspect(raw))


if __name__ == '__main__':
    unittest.main()
