"""Python wire oracle and Node Web Crypto, with synthetic non-video bytes."""
import hashlib
import json
from pathlib import Path
import subprocess
import unittest

ROOT = Path(__file__).resolve().parent
MIB = 1048576


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(',', ':')).encode('ascii')


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def fixture(profile='portrait-1080p', frames=1, artifact=b'original synthetic non-video bytes'):
    w,h = (1080,1920) if profile == 'portrait-1080p' else (1920,1080)
    size = w*h*3//2*frames
    scratch = 2*size + size//frames + 16*MIB
    source = sha(b'synthetic source label')
    intent = canonical(dict(schema='mc-native-prerender-intent-v1',scope='SYNTHETIC_FIXTURE_ONLY',
        recipe='mc-native-lossless-h264-crf0-cpu1-v1',renderer_git_blob='715af42926ba966bcf6dc0b559fbf2f579efb89c',
        source_sha256=source,source_bytes=size,profile=profile,width=w,height=h,frames=frames,fps=30,
        pixel_format='yuv420p',output_codec='h264',audio='NONE',threads=1,work_bytes=scratch,planned_scratch=scratch,
        max_output_bytes=16*MIB,publication='HOLD',privacy='PENDING',rights='UNVERIFIED',human_approved=False))
    body = dict(schema='mc-native-lossless-v1',profile=profile,width=w,height=h,fps=30,frames=frames,
        duration_numerator=frames,duration_denominator=30,pixel_format='yuv420p',codec='h264',audio='NONE',
        source_sha256=source,source_bytes=size,artifact_sha256=sha(artifact),artifact_bytes=len(artifact),
        review_status='PENDING',human_approved=False,publication='HOLD',privacy='PENDING',rights='UNVERIFIED')
    manifest = canonical(dict(body,candidate_id=sha(canonical(body))))
    result = canonical(dict(schema='mc-native-prerender-result-v1',intent_sha256=sha(intent),
        job=sha(b'MC-NATIVE-PRERENDER-INTENT-V1\0'+intent),source_sha256=source,artifact_sha256=sha(artifact),
        artifact_bytes=len(artifact),manifest_sha256=sha(manifest),candidate_id=sha(canonical(body)),publication='HOLD'))
    return intent,artifact,manifest,result


class ResultTests(unittest.TestCase):
    def inspect(self, values, pins=None, mutate=False, oversize=False):
        program = """import {inspectNativeResult} from './native_result_browser.mjs';
let s=''; for await (const c of process.stdin) s+=c;
const x=JSON.parse(s), a=x.values.map(h=>new Uint8Array(Buffer.from(h,'hex')));
if(x.oversize) a[1]=new Uint8Array(16*1048576+1);
try { const p=inspectNativeResult(...a,...x.pins); if(x.mutate) a.forEach(b=>b.fill(0));
const result=await p; console.log(JSON.stringify({result,frozen:Object.isFrozen(result)})); }
catch(e) { console.log(JSON.stringify({refused:true})); }"""
        p = subprocess.run(['node','--input-type=module','-e',program],cwd=ROOT,
            input=json.dumps(dict(values=[v.hex() for v in values],pins=pins or [sha(values[0]),sha(values[3])],
                mutate=mutate,oversize=oversize)),text=True,capture_output=True,timeout=5,check=True)
        self.assertEqual(p.stderr,'')
        return json.loads(p.stdout)

    def test_exact_cross_runtime_result(self):
        for profile in ('portrait-1080p','landscape-1080p'):
            for frames in (1,15,30):
                with self.subTest(profile=profile,frames=frames):
                    v=fixture(profile,frames)
                    expected=dict(json.loads(v[3]),result_sha256=sha(v[3]),inspection_only=True,
                        physical_audit='NOT_CHECKED',worker_authentication='NOT_CHECKED',privacy='PENDING',
                        rights='UNVERIFIED',human_approved=False)
                    self.assertEqual(self.inspect(v),dict(result=expected,frozen=True))

    def test_pin_and_substitution_refusals(self):
        v=fixture(); pins=[sha(v[0]),sha(v[3])]
        for bad in (['0'*64,pins[1]],[pins[0],'0'*64],[pins[0],pins[1].upper()]):
            self.assertEqual(self.inspect(v,pins=bad),{'refused':True})
        other=fixture('landscape-1080p',2,b'other original bytes')
        for i in range(4):
            changed=list(v); changed[i]=other[i]
            self.assertEqual(self.inspect(changed,pins=pins),{'refused':True})

    def test_rehashed_result_fields_refused(self):
        v=fixture(); model=json.loads(v[3])
        for key,value in dict(job='0'*64,intent_sha256='0'*64,artifact_sha256='0'*64,artifact_bytes=0,
            manifest_sha256='0'*64,candidate_id='0'*64,source_sha256='0'*64,publication='OPEN',schema='v2',extra=1).items():
            with self.subTest(key=key):
                self.assertEqual(self.inspect((*v[:3],canonical(model|{key:value}))),{'refused':True})

    def test_rehashed_manifest_and_candidate_refused(self):
        v=fixture(); body=json.loads(v[2]); body.pop('candidate_id')
        for key,value in dict(width=1920,frames=2,codec='av1',human_approved=True,publication='OPEN',
            privacy='PASS',rights='VERIFIED',review_status='CLEAR').items():
            changed=body|{key:value}; candidate=sha(canonical(changed)); manifest=canonical(dict(changed,candidate_id=candidate))
            result=canonical(json.loads(v[3])|dict(manifest_sha256=sha(manifest),candidate_id=candidate))
            with self.subTest(key=key): self.assertEqual(self.inspect((*v[:2],manifest,result)),{'refused':True})

    def test_canonical_bounds_and_snapshot(self):
        v=fixture()
        for i in range(4):
            changed=list(v); changed[i]=b''
            self.assertEqual(self.inspect(changed),{'refused':True})
        for i in (0,2,3):
            changed=list(v); changed[i]+=b'\n'
            self.assertEqual(self.inspect(changed),{'refused':True})
        self.assertEqual(self.inspect(v,oversize=True),{'refused':True})
        self.assertEqual(self.inspect(v,mutate=True),self.inspect(v))


if __name__ == '__main__':
    unittest.main()
