"""Full append parity/latency using the exact existing capacity fixture.
Run BINARY BINARY_SHA256 PRIOR_BATCH_FIXTURE NEW_WORKDIR.
"""
import json,pathlib,shutil,statistics,sys,time
from unittest.mock import patch
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"src/assistx"))
import retention_rolling as roll
from retention_collector import digest,collect_one
from retention_pending import object_bytes

B=pathlib.Path(sys.argv[1]);BP=sys.argv[2];F,D=map(pathlib.Path,sys.argv[3:]);D.mkdir()
root=D/"custody";shutil.copytree(F/"custody",root)
source=D/"source.log";shutil.copyfile(F/"source.log",source)
s=source.stat();ident=(s.st_dev,s.st_ino)
def pin(p):return digest(p.read_bytes())
def gate():
 io=float(next(l for l in pathlib.Path("/proc/pressure/io").read_text().splitlines() if l.startswith("full ")).split()[1].split("=")[1])
 mem={l.split(":")[0]:int(l.split()[1]) for l in pathlib.Path("/proc/meminfo").read_text().splitlines() if l.startswith(("MemAvailable:","SwapFree:"))}
 assert io<5 and (mem["MemAvailable"]>=1048576 or mem["SwapFree"]>0),("resource HOLD",io,mem)
 return io
# Recover the exact final external head from the fixture's original claim objects.
claims={}
for p in root.iterdir():
 if not p.is_file() or p.stat().st_size>2048:continue
 try:c=json.loads(p.read_bytes())
 except (ValueError,UnicodeError):continue
 if isinstance(c,dict) and c.get("schema")=="retention-source-progress.v1":
  assert pin(p)==p.name
  claims[c["start"]]=(c,p)
rows=sorted(claims.values(),key=lambda x:x[0]["start"]);assert len(rows)==128
heads=[p.name for c,p in rows]
def binding(c):return root/c["late_manifest_sha256"] if c["late_manifest_sha256"] else None
# Construct the 127-prefix base using exact existing claims and native collector.
p127=D/"journal-127.sgj";shutil.copyfile(F/"journal-96.sgj",p127)
for i in range(96,127):
 if i%8==0:gate()
 c,p=rows[i];prior,prev=rows[i-1]
 collect_one(B,p127,source,root,p,p.name,binding(c),prev,binding(prior))
bases={64:F/"journal-64.sgj",96:F/"journal-96.sgj",127:p127}
measurements=[]
for n,base in bases.items():
 old=[];new=[];result_hash=None
 for k in range(5):
  gate()
  outputs=[]
  for mode in (("reference","batch") if k%2==0 else ("batch","reference")):
   db=D/f"{n}-{k}-{mode}.sgj";shutil.copyfile(base,db)
   t=time.perf_counter()
   r=roll.advance(B,db,source,root,ident,heads[n-1],heads[n],batch_binary_pin=BP if mode=="batch" else None)
   elapsed=time.perf_counter()-t
   (new if mode=="batch" else old).append(elapsed)
   assert r["accepted_spans"]==n+1 and r["pending_sequences"]==([1] if n<127 else [])
   outputs.append((r,pin(db)))
  assert outputs[0]==outputs[1]
  result_hash=outputs[0][1]
  if n==127:assert result_hash==pin(F/"journal-128.sgj")
 m=dict(prior_spans=n,successor_spans=n+1,reference_seconds=old,batch_seconds=new,
        reference_median=statistics.median(old),batch_median=statistics.median(new),
        speedup=statistics.median(old)/statistics.median(new),journal_sha256=result_hash)
 measurements.append(m);print("MEASUREMENT "+json.dumps(m,sort_keys=True),flush=True)
gate()
db=D/"controls.sgj";shutil.copyfile(bases[64],db);before=pin(db);controls=[]
def reject(name,fn):
 try:fn()
 except (ValueError,RuntimeError,OSError):pass
 else:raise AssertionError(name)
 assert pin(db)==before;controls.append(name)
def go(head=heads[63],successor=heads[64],bp=BP):
 return roll.advance(B,db,source,root,ident,head,successor,batch_binary_pin=bp)
reject("wrong_binary_pin",lambda:go(bp="0"*64))
reject("wrong_successor",lambda:go(successor="0"*64))
reject("stale_head",lambda:go(head=heads[62]))
# Inject refusal and malformed result into the explicit batch branch; prove no reference fallback.
original=roll.native
calls=[]
def refuse(*args,**kw):
 calls.append(args[2])
 raise RuntimeError("simulated batch refusal")
with patch.object(roll,"native",refuse):
 reject("batch_refusal_no_fallback",go)
assert calls==["journal-retention-audit-source-batch"]
def malformed(*args,**kw):
 r=original(*args,**kw);r["rows"][0]["source_sha256"]="0"*64;return r
with patch.object(roll,"native",malformed):
 reject("malformed_receipt",go)
p=root/rows[0][0]["source_sha256"];saved=p.read_bytes()
try:
 p.write_bytes(b"bad")
 reject("changed_custody",go)
finally:p.write_bytes(saved)
assert pin(db)==before
print(json.dumps(dict(status="PASS",measurements=measurements,paired_comparisons=15,controls=controls,
    binary_sha256=BP,scope="private complete append operations"),sort_keys=True))
