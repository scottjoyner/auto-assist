"""Qualify accepted-prefix audit on disposable native fixture journals."""
import json,pathlib,shutil,subprocess,sys
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"src/assistx"))
from retention_snapshot import apply,plan
from retention_collector import DP,OP,digest
from retention_pending import audit
B,F,D=map(pathlib.Path,sys.argv[1:]);D.mkdir()
root=D/"custody";root.mkdir();db=D/"journal.sgj"
subprocess.run([str(B),"journal-init",str(db),"ComputationalRetention","computational_retention_v1","1"],check=True)
scope=("a"*64,"b"*64,"c"*64)
lines=F.read_bytes().splitlines(keepends=True)
ds={json.loads(x[len(DP):])["sequence"]:x for x in lines if x.startswith(DP)}
os={json.loads(x[len(OP):])["decision_sequence"]:x for x in lines if x.startswith(OP)}
raw=b"start\n"+ds[1]+b"middle\n"+ds[2]+os[2]+b"later\n"+os[1]
source=D/"source.log";source.write_bytes(raw);sp=digest(raw)
steps,_=plan(raw,*scope);heads=[digest(c) for c,m in steps]
def pin(p):return digest(p.read_bytes())
def view(i,db=db,root=root):return audit(B,db,root,sp,*scope,heads[i])
expected=[[],[1],[1],[1,2],[1],[1],[]]
results=[]
for i in range(7):
 apply(B,db,source,root,sp,*scope,i,heads[i-1] if i else None)
 before=pin(db);v=view(i)
 assert v["pending_sequences"]==expected[i] and v["accepted_spans"]==i+1 and pin(db)==before
 assert v["historical_source_reads"]==i+1
 assert [r["sequence"] for r in v["observations"] if r["state"]=="reported_outcome"]==([] if i<4 else [2] if i<6 else [1,2])
 results.append(v)
 if i==3:shutil.copyfile(db,D/"shorter.sgj")
controls=[]
def reject(name,fn,target=db):
 before=pin(target)
 try:fn()
 except (ValueError,RuntimeError,OSError):pass
 else:raise AssertionError(name)
 assert pin(target)==before;controls.append(name)
reject("stale_head",lambda:view(3))
reject("shorter_journal",lambda:view(6,db=D/"shorter.sgj"),D/"shorter.sgj")
def bad_custody(name,p,delete=False):
 dest=D/name;shutil.copytree(root,dest)
 if delete:(dest/p).unlink()
 else:(dest/p).write_bytes(b"bad")
 reject(name,lambda:view(6,root=dest))
bad_custody("missing_historical_line",digest(ds[1]),True)
bad_custody("changed_historical_line",digest(ds[1]))
bad_custody("changed_historical_claim",heads[1])
bad_custody("missing_historical_binding",digest(steps[4][1]),True)
bad_custody("changed_snapshot",sp)
# Native graph corruption via an ordinary mutation of a disposable copy.
bad=D/"corrupt.sgj";shutil.copyfile(db,bad)
node=D/"node.json";node.write_text(json.dumps(dict(id="RetentionDecision_"+"c"*64+"_1",labels=["ComputationalRetentionDecision"],properties={},embedding=[1.0])))
subprocess.run([str(B),"journal-node",str(bad),"ComputationalRetention",str(node)],check=True)
reject("historical_decision_corruption",lambda:view(6,db=bad),bad)
(D/"views.json").write_text(json.dumps(results,sort_keys=True))
print(json.dumps(dict(status="PASS",views=7,historical_source_reads=sum(v["historical_source_reads"] for v in results),pending_trace=expected,controls=controls,journal_sha256=pin(db)),sort_keys=True))
