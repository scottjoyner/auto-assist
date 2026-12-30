"""Private fixture qualification of the existing AssistX snapshot/collector.

Exit a child at completed boundaries, not inside native journal writes.
No live source, runtime startup, or service operation.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src/assistx"))
import retention_collector as collector
import retention_snapshot as snapshot

SCOPE = ("a"*64, "b"*64, "c"*64)

def pin(p):
    return collector.digest(p.read_bytes())

def worker(binary, d, index, expected, cut):
    original = collector.native
    def boundary(b, j, command, *args, **kwargs):
        if cut == "custody":
            os._exit(70)
        result = original(b, j, command, *args, **kwargs)
        if command == cut and result is not None:
            os._exit(70)
        return result
    collector.native = boundary
    result = snapshot.apply(binary, d/"journal.sgj", d/"source.log", d/"custody",
                            pin(d/"source.log"), *SCOPE, index,
                            None if expected == "genesis" else expected)
    print(json.dumps(result, sort_keys=True))

if len(sys.argv) > 1 and sys.argv[1] == "worker":
    worker(Path(sys.argv[2]), Path(sys.argv[3]), int(sys.argv[4]), sys.argv[5], sys.argv[6])
    sys.exit(0)

B,F,D = map(Path,sys.argv[1:])
D.mkdir()
lines=F.read_bytes().splitlines(keepends=True)
dp,op=collector.DP,collector.OP
ds={json.loads(x[len(dp):])["sequence"]:x for x in lines if x.startswith(dp)}
oset={json.loads(x[len(op):])["decision_sequence"]:x for x in lines if x.startswith(op)}
assert sorted(ds)==sorted(oset)==[1,2]
raw=b"start\n"+ds[1]+b"middle\n"+ds[2]+oset[2]+b"later\n"+oset[1]
steps,pending=snapshot.plan(raw,*SCOPE)
assert len(steps)==7 and pending==[]
pins=[collector.digest(c) for c,m in steps]

def init(name):
    d=D/name
    d.mkdir()
    (d/"custody").mkdir()
    (d/"source.log").write_bytes(raw)
    subprocess.run([str(B),"journal-init",str(d/"journal.sgj"),
                    "ComputationalRetention","computational_retention_v1","1"],check=True)
    return d

def step(d,i,cut="none",expected=0):
    prev=pins[i-1] if i else "genesis"
    p=subprocess.run([sys.executable,str(Path(__file__).resolve()),"worker",str(B),
                      str(d),str(i),prev,cut],capture_output=True,text=True,timeout=60)
    assert p.returncode==expected,(d.name,i,cut,p.returncode,p.stderr)
    if expected==0:
        r=json.loads(p.stdout)["receipt"]
        assert r["stream_head_sha256"]==pins[i] and not r["execution_authorized"]
        return r

def head(d,i,journal=None):
    c,m=steps[i]
    claim=json.loads(c)
    root=d/"custody"
    cp=root/pins[i]
    source=root/claim["source_sha256"]
    mp=root/collector.digest(m) if m is not None else "-"
    assert cp.is_file() and source.is_file()
    return collector.native(B,journal or d/"journal.sgj","journal-retention-read-source-head",
                            cp,pins[i],source,mp,probe=True)

baseline=init("baseline")
for i in range(7):step(baseline,i)
expected_final=pin(baseline/"journal.sgj")
cases=[
    ("custody",1,"custody",False),
    ("decision",1,"journal-retention-ingest-segment",False),
    ("late_outcome",4,"journal-retention-ingest-late-outcomes",False),
    ("cursor_ack",6,"journal-retention-ingest-source-progress",True),
]
results=[]
for name,index,cut,committed in cases:
    d=init(name)
    db=d/"journal.sgj"
    for i in range(index):step(d,i)
    prior=d/"prior.sgj";shutil.copyfile(db,prior)
    prior_hash=pin(prior)
    step(d,index,cut,70)
    assert head(d,index-1) is not None if not committed else head(d,index-1) is None
    assert (head(d,index) is not None)==committed
    # A retained successor commitment rejects the shorter journal.
    assert head(d,index,prior) is None and pin(prior)==prior_hash
    step(d,index)
    assert head(d,index)["stream_head_sha256"]==pins[index]
    before=pin(db);step(d,index);assert pin(db)==before
    for i in range(index+1,7):step(d,i)
    final=pin(db)
    assert final==expected_final,(name,final,expected_final)
    assert head(d,6)["next_offset"]==len(raw)
    assert (d/"custody"/collector.digest(raw)).read_bytes()==raw
    results.append(dict(cut=name,index=index,exit=70,successor_committed_before_exit=committed,
                        exact_retry=True,shorter_journal_refused=True,journal_sha256=final))
print(json.dumps(dict(status="PASS",source_bytes=len(raw),baseline_sha256=expected_final,
    cuts=results,exact_retries=4,shorter_journal_refusals=4,scope="completed subprocess boundaries"),sort_keys=True))
