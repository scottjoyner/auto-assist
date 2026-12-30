"""Native integration test of bounded append acquisition; disposable fixtures."""
import json,pathlib,subprocess,sys
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"src/assistx"))
from retention_collector import DP,OP,digest
from retention_snapshot import apply,plan
from retention_append import advance
B,F,D=map(pathlib.Path,sys.argv[1:]);D.mkdir()
scope=("a"*64,"b"*64,"c"*64)
lines=F.read_bytes().splitlines(keepends=True)
ds={json.loads(x[len(DP):])["sequence"]:x for x in lines if x.startswith(DP)}
os={json.loads(x[len(OP):])["decision_sequence"]:x for x in lines if x.startswith(OP)}
parts=[b"start\n",ds[1],b"middle\n",ds[2],os[2],b"later\n",os[1]]
raw=b"".join(parts)
def init(name):
 d=D/name;d.mkdir();(d/"custody").mkdir()
 subprocess.run([str(B),"journal-init",str(d/"journal.sgj"),"ComputationalRetention","computational_retention_v1","1"],check=True)
 return d
def pin(p):return digest(p.read_bytes())
base=init("baseline");s=base/"source.log";s.write_bytes(raw)
steps,_=plan(raw,*scope)
prev=None
for i,(c,m) in enumerate(steps):
 r=apply(B,base/"journal.sgj",s,base/"custody",digest(raw),*scope,i,prev)
 prev=r["receipt"]["stream_head_sha256"]
expected=pin(base/"journal.sgj")
d=init("append");db=d/"journal.sgj";root=d/"custody";source=d/"source.log";source.write_bytes(b"")
st=source.stat();identity=(st.st_dev,st.st_ino)
oldsp=head=None;prefix=b"";views=[]
def run(sp):return advance(B,db,source,root,identity,scope,sp,oldsp,head)
def append(b):
 with source.open("ab") as f:f.write(b)
for i,line in enumerate(parts):
 if i==4:
  cut=len(line)//2
  append(line[:cut]);before=pin(db)
  r=run(digest(prefix));assert r["status"]=="NO_NEW_COMPLETE_LINE" and r["acquisition"]["withheld_bytes"]==cut and pin(db)==before
  append(line[cut:])
 else:append(line)
 prefix+=line
 r=run(digest(prefix));assert r["status"]=="ADVANCED"
 head,oldsp=r["accepted_head"],r["accepted_snapshot"]
 assert r["view"]["accepted_bytes"]==len(prefix)
 views.append(r["view"]["pending_sequences"])
 before=pin(db);assert run(digest(prefix))["status"]=="NO_NEW_COMPLETE_LINE" and pin(db)==before
assert views==[[],[1],[1],[1,2],[1],[1],[]] and pin(db)==expected
controls=[]
def reject(name,sp):
 before=pin(db)
 try:run(sp)
 except (ValueError,RuntimeError,OSError):pass
 else:raise AssertionError(name)
 assert pin(db)==before;controls.append(name)
reject("wrong_snapshot_pin","0"*64)
source.write_bytes(raw[:-1]);reject("truncated",digest(raw[:-1]))
source.write_bytes(b"other\n"+raw[len(parts[0]):]);reject("rewritten_prefix",pin(source))
source.write_bytes(raw);source.rename(d/"rotated.log");source.write_bytes(raw);reject("replacement",digest(raw))
print(json.dumps(dict(status="PASS",spans=7,unchanged_polls=7,partial_withheld=1,
 controls=controls,pending_trace=views,source_bytes=len(raw),journal_sha256=expected),sort_keys=True))
