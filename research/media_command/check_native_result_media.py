"""MC-TR-004: local-only producer-to-Web-Crypto acceptance on original synthetic video.

Supply the exact pinned Video Automation media_native_profile.py as argv[1].
Run from a checkout containing the MC-TR-003 adapters and prerender_handoff.py.
No coordinator imports, worker authentication, browser playback or publication.
"""
import ast
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
PINS = {
    'media_native_profile.py': '715af42926ba966bcf6dc0b559fbf2f579efb89c',
    'prerender_handoff.py': '19d91657f2a65206952af7db4df4fcaeec83d7cd',
    'native_intent_browser.mjs': '561e6f9a09e2aa8e706477e740353802a3249b91',
    'native_result_browser.mjs': 'c2384e8c7098d4af5da19fca8ccd842ed295689e',
}


def require(condition, label):
    if not condition:
        raise RuntimeError(label)


def pinned(path, name):
    raw = path.read_bytes()
    blob = hashlib.sha1(b'blob %d\0' % len(raw) + raw).hexdigest()
    require(blob == PINS[name], 'source blob mismatch: ' + name)
    return raw


def load_producer(path):
    raw = pinned(path, 'media_native_profile.py')
    spec = importlib.util.spec_from_file_location('mc004_native', path)
    native = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = native
    exec(compile(raw, str(path), 'exec'), native.__dict__)
    return native


def load_wire(native):
    # Execute the exact pinned pure wire functions, not coordinator/store code.
    raw = pinned(ROOT/'prerender_handoff.py', 'prerender_handoff.py')
    tree = ast.parse(raw)
    functions = {'intent', 'check', 'job', 'result'}
    constants = {'RECIPE', 'RENDERER_BLOB', 'MAX_SPEC'}
    selected = [n for n in tree.body if
        (isinstance(n, ast.FunctionDef) and n.name in functions) or
        (isinstance(n, ast.Assign) and len(n.targets) == 1 and
         isinstance(n.targets[0], ast.Name) and n.targets[0].id in constants)]
    require(len(selected) == 7, 'wire function census mismatch')
    ns = dict(native=native, hashlib=hashlib, json=json)
    exec(compile(ast.Module(body=selected, type_ignores=[]), 'pinned-wire', 'exec'), ns)
    return ns


def inspect(values, pins, mutate=False):
    program = """import {inspectNativeResult} from './native_result_browser.mjs';
let s=''; for await (const c of process.stdin) s+=c;
const x=JSON.parse(s), a=x.values.map(h=>new Uint8Array(Buffer.from(h,'hex')));
try { const p=inspectNativeResult(...a,...x.pins); if(x.mutate) a.forEach(b=>b.fill(0));
const result=await p; console.log(JSON.stringify({result,frozen:Object.isFrozen(result)})); }
catch(e) { console.log(JSON.stringify({refused:true})); }"""
    r = subprocess.run(['node','--input-type=module','-e',program], cwd=ROOT,
        input=json.dumps(dict(values=[v.hex() for v in values],pins=pins,mutate=mutate)),
        text=True,capture_output=True,timeout=10,check=True)
    require(not r.stderr, 'unexpected Node stderr')
    return json.loads(r.stdout)


def generate(root, native, wire, profile):
    w,h = (1080,1920) if profile == 'portrait-1080p' else (1920,1080)
    frames = 3
    raw = b''.join((bytes([30+i])*(w//2)+bytes([160-i])*(w//2))*h +
        bytes([100+i])*(w*h//4)+bytes([140-i])*(w*h//4) for i in range(frames))
    source = root/(profile+'.raw')
    source.write_bytes(raw)
    plan = native.Plan(profile,frames,native.digest(raw))
    budget = native.admit(plan,native.MAX_WORK)
    spec = wire['intent'](plan,work_bytes=budget)
    artifact,manifest = native.build(source,plan,work_bytes=budget)
    native.audit(source,plan,artifact,manifest,work_bytes=budget)
    result = wire['result'](spec,artifact,manifest,expected_pin=native.digest(spec))
    require(source.read_bytes() == raw, 'source changed')
    values = (spec,artifact,manifest,result)
    pins = [native.digest(spec),native.digest(result)]
    expected = dict(json.loads(result),result_sha256=pins[1],inspection_only=True,
        physical_audit='NOT_CHECKED',worker_authentication='NOT_CHECKED',privacy='PENDING',
        rights='UNVERIFIED',human_approved=False)
    observed = inspect(values,pins)
    require(observed == dict(result=expected,frozen=True), 'descriptor mismatch')
    require(inspect(values,pins,mutate=True) == observed, 'snapshot mismatch')
    print(json.dumps(dict(profile=profile,frames=frames,raw_bytes=len(raw),artifact_bytes=len(artifact),
        source_sha256=plan.source_sha256,intent_sha256=pins[0],artifact_sha256=native.digest(artifact),
        manifest_sha256=native.digest(manifest),result_sha256=pins[1],candidate_id=expected['candidate_id'],
        scratch_bytes=budget,producer_audit='PASS',descriptor='PASS',mutation_parity='PASS'),sort_keys=True),flush=True)
    return values,pins


def main():
    require(len(sys.argv)==2,'usage: check_native_result_media.py /path/to/media_native_profile.py')
    for name in ('native_intent_browser.mjs','native_result_browser.mjs'):
        pinned(ROOT/name,name)
    native = load_producer(Path(sys.argv[1]).resolve())
    wire = load_wire(native)
    with tempfile.TemporaryDirectory(prefix='mc004-') as tmp:
        cases = [generate(Path(tmp),native,wire,p) for p in ('portrait-1080p','landscape-1080p')]
        refusals = 0
        for (values,pins),(other,_) in (cases, cases[::-1]):
            for index in range(4):
                changed = list(values)
                changed[index] = other[index]
                require(inspect(changed,pins) == {'refused':True}, 'cross-profile substitution accepted')
                refusals += 1
            changed = list(values)
            changed[1] = changed[1][:-1] + bytes([changed[1][-1]^1])
            require(inspect(changed,pins) == {'refused':True}, 'artifact mutation accepted')
            refusals += 1
        print(f'PASS: 2 producer builds, 2 independent native audits, 2 descriptor matches, '
              f'2 snapshot controls, {refusals} substitution/mutation refusals; publication HOLD')


if __name__ == '__main__':
    main()
