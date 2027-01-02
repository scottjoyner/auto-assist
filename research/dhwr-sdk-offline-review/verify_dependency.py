"""Verify exact pinned Rust build scope before offline compilation."""
import hashlib
from pathlib import Path
ROOT=Path(__file__).resolve().parent
dependency=ROOT.parent/'sensorgraft'
expected={}
for line in (ROOT/'sensorgraft.manifest').read_text().splitlines():
    sha,path=line.split(' ',1)
    if path in expected: raise SystemExit('duplicate manifest path')
    expected[path]=sha
actual={}
for base in ['src','tests','examples','Cargo.toml','Cargo.lock','research/mfck']:
    root=dependency/base
    for p in ([root] if root.is_file() else root.rglob('*')):
        if p.is_symlink(): raise SystemExit('symlink in build scope')
        if p.is_file():
            data=p.read_bytes()
            actual[str(p.relative_to(dependency))]=hashlib.sha1(b'blob '+str(len(data)).encode()+b'\0'+data).hexdigest()
if actual!=expected: raise SystemExit('dependency file identity or inventory mismatch')
print(f'PINNED_RUST_SCOPE_EXACT {len(actual)}')
