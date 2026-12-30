"""Native continuation across old snapshot caps; private fixture."""
import json,pathlib,subprocess,sys
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"src/assistx"))
from retention_collector import DP,OP,CAP,digest,custody,collect_one
from retention_snapshot import plan
from retention_rolling import history,capture_next,next_claim,advance
B,F,D=map(pathlib.Path,sys.argv[1:]);D.mkdir()
root=D/"custody";root.mkdir();db=D/"journal.sgj";source=D/"source.log"
subprocess.run([str(B),"journal-init",str(db),"ComputationalRetention","computational_retention_v1","1"],check=True)
lines=F.read_bytes().splitlines(keepends=True)
decision=next(x for x in lines if x.startswith(DP))
seq=json.loads(decision[len(DP):])["sequence"]
outcome=next(x for x in lines if x.startswith(OP) and json.loads(x[len(OP):])["decision_sequence"]==seq)
raw=decision+b"".join((f"{i:03d}".encode()+b"x"*2044+b"\n") for i in range(63))
assert len(raw)<CAP
source.write_bytes(raw);s=source.stat();identity=(s.st_dev,s.st_ino)
steps,_=plan(raw,"a"*64,"b"*64,"c"*64);assert len(steps)==64
prev=prev_m=None
for c,m in steps:
 cp=custody(root,c);mp=custody(root,m) if m else None
 head=digest(c);collect_one(B,db,source,root,cp,head,mp,prev,prev_m)
 prev,prev_m=cp,mp
def pin():return digest(db.read_bytes())
def append(x):
 with source.open("ab") as f:f.write(x)
def approve():
 rows,ds,oset=history(B,db,root,head)
 line=capture_next(source,identity,rows)
 c,m=next_claim(rows,ds,oset,line)
 return digest(c)
def go():
 global head
 p=approve()
 r=advance(B,db,source,root,identity,head,p);head=p
 return r
append(b"z"*4095+b"\n")
r=go();assert r["accepted_spans"]==65 and r["accepted_bytes"]>CAP and r["pending_sequences"]==[seq]
append(outcome[:len(outcome)//2]);before=pin()
assert advance(B,db,source,root,identity,head,None)["status"]=="NO_COMPLETE_LINE" and pin()==before
append(outcome[len(outcome)//2:])
r=go();assert r["accepted_spans"]==66 and r["pending_sequences"]==[]
before=pin();controls=[]
def reject(name,fn):
 try:fn()
 except (ValueError,RuntimeError,OSError):pass
 else:raise AssertionError(name)
 assert pin()==before;controls.append(name)
reject("stale_head",lambda:history(B,db,root,digest(steps[-1][0])))
append(b"last\n")
reject("wrong_successor",lambda:advance(B,db,source,root,identity,head,"0"*64))
saved=source.read_bytes()
source.write_bytes(b"!" + saved[1:])
reject("rewritten_prefix",lambda:advance(B,db,source,root,identity,head,None))
source.write_bytes(saved[:100])
reject("truncated",lambda:advance(B,db,source,root,identity,head,None))
source.write_bytes(saved);source.rename(D/"old.log");source.write_bytes(saved)
reject("replaced_inode",lambda:advance(B,db,source,root,identity,head,None))
print(json.dumps(dict(status="PASS",accepted_spans=66,accepted_bytes=r["accepted_bytes"],
    cross_window_outcome=True,partial_withheld=True,controls=controls,journal_sha256=before),sort_keys=True))
