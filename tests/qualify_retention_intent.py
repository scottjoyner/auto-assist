"""Private native fixture, completed-operation exits only."""
import json,os,pathlib,shutil,subprocess,sys
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"src/assistx"))
import retention_append as app
import retention_collector as col
from retention_intent import derive,execute
from retention_snapshot import plan,apply
from retention_pending import audit
S=("a"*64,"b"*64,"c"*64)
def pin(p):return col.digest(p.read_bytes())
def worker(b,d,ip,cut):
    orig=col.native
    def wrap(binary,journal,command,*args,**kwargs):
        r=orig(binary,journal,command,*args,**kwargs)
        if command==cut and r is not None:os._exit(70)
        return r
    col.native=wrap
    old_apply=app.apply
    def after_custody(*args,**kwargs):
        if cut=="custody":os._exit(70)
        return old_apply(*args,**kwargs)
    app.apply=after_custody
    print(json.dumps(execute(b,d/"journal.sgj",d/"source.log",d/"custody",ip,pin(ip)),sort_keys=True))
if len(sys.argv)>1 and sys.argv[1]=="worker":
    worker(pathlib.Path(sys.argv[2]),pathlib.Path(sys.argv[3]),pathlib.Path(sys.argv[4]),sys.argv[5]);sys.exit()
B,F,D=map(pathlib.Path,sys.argv[1:]);D.mkdir()
lines=F.read_bytes().splitlines(keepends=True)
ds={json.loads(x[len(col.DP):])["sequence"]:x for x in lines if x.startswith(col.DP)}
oset={json.loads(x[len(col.OP):])["decision_sequence"]:x for x in lines if x.startswith(col.OP)}
parts=[b"start\n",ds[1],b"middle\n",ds[2],oset[2],b"later\n",oset[1]]
raw=b"".join(parts);steps,_=plan(raw,*S);heads=[col.digest(c) for c,m in steps]
def init(n):
 d=D/n;d.mkdir();(d/"custody").mkdir();(d/"source.log").write_bytes(b"")
 subprocess.run([str(B),"journal-init",str(d/"journal.sgj"),"ComputationalRetention","computational_retention_v1","1"],check=True)
 return d
def append(d,i):
 with (d/"source.log").open("ab") as f:f.write(parts[i])
def first(d):
 append(d,0);p=d/"source.log";sp=pin(p)
 r=apply(B,d/"journal.sgj",p,d/"custody",sp,*S,0,None)
 assert r["receipt"]["stream_head_sha256"]==heads[0]
 return sp
def intent(d,i,prev):
 append(d,i);p=d/"source.log";root=d/"custody";s=p.stat()
 sp=pin(p);col.custody(root,p.read_bytes())
 raw=derive(root,sp,S,(s.st_dev,s.st_ino),prev,heads[i-1])
 q=d/f"intent-{i}.json";q.write_bytes(raw)
 assert json.loads(raw)["successor"]==heads[i]
 return q,sp
def run(d,ip,cut="none",code=0):
 r=subprocess.run([sys.executable,str(pathlib.Path(__file__).resolve()),"worker",str(B),str(d),str(ip),cut],capture_output=True,text=True,timeout=60)
 assert r.returncode==code,(d.name,cut,r.returncode,r.stderr)
 return json.loads(r.stdout) if code==0 else None
base=init("baseline");sp=first(base)
for i in range(1,7):
 q,sp=intent(base,i,sp);assert run(base,q)["status"]=="ADVANCED"
expected=pin(base/"journal.sgj")
cases=[("custody",1,"custody"),("decision",1,"journal-retention-ingest-segment"),
       ("outcome",4,"journal-retention-ingest-late-outcomes"),("ack",6,"journal-retention-ingest-source-progress")]
rows=[]
for name,index,cut in cases:
 d=init(name);db=d/"journal.sgj";sp=first(d)
 for i in range(1,index):
  q,sp=intent(d,i,sp);run(d,q)
 q,sp=intent(d,index,sp);prior=d/"prior.sgj";shutil.copyfile(db,prior)
 run(d,q,cut,70)
 if name=="ack":
  # Source may grow after commit; recover only the already committed intent.
  with (d/"source.log").open("ab") as f:f.write(b"incomplete")
  before=pin(db);r=run(d,q)
  assert r["status"]=="RECOVERED_COMMITTED" and pin(db)==before
 else:
  r=run(d,q);assert r["status"]=="ADVANCED"
 assert r["accepted_head"]==heads[index]
 before=pin(db);assert run(d,q)["status"]=="RECOVERED_COMMITTED" and pin(db)==before
 for i in range(index+1,7):
  q,sp=intent(d,i,sp);run(d,q)
 assert pin(db)==expected
 rows.append(dict(cut=name,exit=70,recovered=True,exact_retry=True,journal_sha256=pin(db)))
# Refuse a wrong intent pin or wrong successor even when self-consistently repinned.
q=base/"intent-6.json";db=base/"journal.sgj";before=pin(db)
def reject(fn):
 try:fn()
 except (ValueError,RuntimeError,OSError):pass
 else:raise AssertionError("unexpected acceptance")
 assert pin(db)==before
reject(lambda:execute(B,db,base/"source.log",base/"custody",q,"0"*64))
bad=base/"wrong-successor.json";v=json.loads(q.read_bytes());v["successor"]="0"*64
bad.write_bytes(json.dumps(v,sort_keys=True,separators=(",",":")).encode())
reject(lambda:execute(B,db,base/"source.log",base/"custody",bad,pin(bad)))
# A valid older intent cannot advance or reset a later current head.
old=base/"intent-1.json"
reject(lambda:execute(B,db,base/"source.log",base/"custody",old,pin(old)))
print(json.dumps(dict(status="PASS",cuts=rows,exact_retries=4,controls=3,
   recovered_after_source_growth=True,baseline_sha256=expected),sort_keys=True))
