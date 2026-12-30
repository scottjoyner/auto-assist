"""File-fed integration qualification using an existing compiled native binary.

Run with python tests/qualify_retention_collector.py BINARY CPP_FIXTURE WORKDIR.
All writes confined to new private fixture directory.
"""
import hashlib
import json
from pathlib import Path
import subprocess
import sys

ADAPTER = Path(__file__).resolve().parents[1] / "src/assistx/retention_collector.py"

B, fixture, D = map(Path, sys.argv[1:])
D.mkdir()
root=D/"custody";root.mkdir()
db=D/"journal.sgj"
subprocess.run([str(B),"journal-init",str(db),"ComputationalRetention","computational_retention_v1","1"],check=True)
def sha(b):return hashlib.sha256(b).hexdigest()
def pin(p):return sha(p.read_bytes())
def file(name,obj):
 p=D/name;p.write_bytes(json.dumps(obj,separators=(",",":")).encode());return p
dp=b"STRATA_RETENTION_V1 ";op=b"STRATA_RETENTION_OUTCOME_V1 "
lines=fixture.read_bytes().splitlines(keepends=True)
ds={json.loads(x[len(dp):])["sequence"]:x for x in lines if x.startswith(dp)}
os={json.loads(x[len(op):])["decision_sequence"]:x for x in lines if x.startswith(op)}
assert sorted(ds)==sorted(os)==[1,2]
raws=[b"startup\n",ds[1],b"ordinary middle\n",ds[2],os[2],b"ordinary later\n",os[1]]
source=D/"source.log";source.write_bytes(b"".join(raws))
claims=[];manifests=[]
for i,raw in enumerate(raws):
 start=sum(map(len,raws[:i]));m=None
 if raw.startswith(op):
  seq=json.loads(raw[len(op):])["decision_sequence"]
  m=file(f"manifest{i}.json",dict(schema="retention-late-outcomes.v1",incarnation_sha256="c"*64,source_sha256=sha(raw),members=[dict(sequence=seq,decision_sha256=sha(ds[seq][len(dp):-1]),outcome_sha256=sha(raw[len(op):-1]))]))
 c=file(f"claim{i}.json",dict(schema="retention-source-progress.v1",collector_sha256="a"*64,stream_sha256="b"*64,incarnation_sha256="c"*64,start=start,end=start+len(raw),source_sha256=sha(raw),previous_sha256=pin(claims[-1]) if claims else None,late_manifest_sha256=pin(m) if m else None))
 claims.append(c);manifests.append(m)
def step(i,**kwargs):
 args=dict(binary=B,journal=db,source=source,root=root,claim_path=claims[i],claim_pin=pin(claims[i]),manifest=manifests[i],previous_claim=claims[i-1] if i else None,previous_manifest=manifests[i-1] if i else None)
 args.update(kwargs)
 command=[sys.executable,str(ADAPTER)]
 for k,v in args.items():
  if v is not None:
   option={"root":"custody","claim_path":"claim"}.get(k,k.replace("_","-"))
   command.extend(["--"+option,str(v)])
 result=subprocess.run(command,capture_output=True,text=True,timeout=120)
 if result.returncode:raise RuntimeError(result.stderr[-2000:])
 return json.loads(result.stdout)
rows=[]
for i in range(len(raws)):
 r=step(i);assert r["next_offset"]==sum(map(len,raws[:i+1])) and r["stream_head_sha256"]==pin(claims[i]) and not r["execution_authorized"] and not r["completeness_verified"]
 before=pin(db);assert step(i)["stream_head_sha256"]==pin(claims[i]) and pin(db)==before
 rows.append(r["disposition"])
controls=[]
def reject(name,i,**kw):
 before=pin(db)
 try:step(i,**kw)
 except (ValueError,RuntimeError):pass
 else:raise AssertionError(name)
 assert pin(db)==before;controls.append(name)
reject("stale_prior",3)
reject("wrong_claim_pin",6,claim_pin="0"*64)
reject("missing_binding",6,manifest=None)
bad=D/"changed.log";bad.write_bytes(source.read_bytes()[:-2]+b"X\n")
reject("changed_source",6,source=bad)
bad=D/"short.log";bad.write_bytes(source.read_bytes()[:-1])
reject("truncated_source",6,source=bad)
assert b"".join((root/sha(x)).read_bytes() for x in raws)==source.read_bytes()
print(json.dumps(dict(status="PASS",spans=len(raws),source_bytes=source.stat().st_size,dispositions=rows,exact_retries=len(raws),controls=controls,journal_sha256=pin(db)),sort_keys=True))
