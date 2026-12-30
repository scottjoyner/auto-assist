"""Run against pinned native executable and compiled C++ receipt fixture."""
import hashlib,json,pathlib,subprocess,sys
B,F,D=map(pathlib.Path,sys.argv[1:]);D.mkdir()
root=D/"custody";root.mkdir();db=D/"journal.sgj"
adapter=pathlib.Path(__file__).resolve().parents[1]/"src/assistx/retention_snapshot.py"
subprocess.run([str(B),"journal-init",str(db),"ComputationalRetention","computational_retention_v1","1"],check=True)
def sha(b):return hashlib.sha256(b).hexdigest()
def pin(p):return sha(p.read_bytes())
dp=b"STRATA_RETENTION_V1 ";op=b"STRATA_RETENTION_OUTCOME_V1 "
lines=F.read_bytes().splitlines(keepends=True)
ds={json.loads(x[len(dp):])["sequence"]:x for x in lines if x.startswith(dp)}
os={json.loads(x[len(op):])["decision_sequence"]:x for x in lines if x.startswith(op)}
raw=b"start\n"+ds[1]+b"middle\n"+ds[2]+os[2]+b"later\n"+os[1]
source=D/"source.log";source.write_bytes(raw)
def step(i,prev,source=source,expected=None,ok=True):
 cmd=[sys.executable,str(adapter),"--binary",str(B),"--journal",str(db),"--source",str(source),"--custody",str(root),"--snapshot-pin",expected or pin(source),"--collector","a"*64,"--stream","b"*64,"--incarnation","c"*64,"--index",str(i),"--previous",prev]
 r=subprocess.run(cmd,capture_output=True,text=True,timeout=120)
 assert (r.returncode==0)==ok,(i,r.stderr)
 return json.loads(r.stdout) if ok else None
prev="genesis";heads=[]
for i in range(7):
 r=step(i,prev);h=r["receipt"]["stream_head_sha256"]
 before=pin(db);assert step(i,prev)["receipt"]["stream_head_sha256"]==h and pin(db)==before
 heads.append(h);prev=h
assert r["receipt"]["next_offset"]==len(raw)
assert r["pending_sequences_in_snapshot"]==[]
before=pin(db);step(6,"0"*64,ok=False);step(6,heads[5],expected="0"*64,ok=False)
step(2,heads[1],ok=False);assert pin(db)==before
bad=D/"orphan.log";bad.write_bytes(os[1]);step(0,"genesis",bad,ok=False)
bad=D/"truncated.log";bad.write_bytes(raw[:-1]);step(0,"genesis",bad,ok=False)
assert pin(db)==before
assert (root/sha(raw)).read_bytes()==raw
print(json.dumps(dict(status="PASS",steps=7,retries=7,controls=5,source_bytes=len(raw),head=heads[-1],journal_sha256=before),sort_keys=True))
