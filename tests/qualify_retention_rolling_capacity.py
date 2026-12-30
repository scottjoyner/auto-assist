"""Measure native history audit scaling and configured 128-span cap.

Private fixture only, no service startup. Timings include real native subprocess
opens/readbacks; setup uses existing collector, not a second journal format.
"""
import json
import pathlib
import subprocess
import sys
import time
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"src/assistx"))
from retention_collector import CAP, DP, OP, collect_one, custody, digest
from retention_snapshot import encode
from retention_rolling import MAX_HISTORY, history, next_claim, capture_next

B,F,D=map(pathlib.Path,sys.argv[1:]);D.mkdir()
root=D/"custody";root.mkdir();db=D/"journal.sgj";source=D/"source.log"
subprocess.run([str(B),"journal-init",str(db),"ComputationalRetention","computational_retention_v1","1"],check=True)
lines=F.read_bytes().splitlines(keepends=True)
d=next(x for x in lines if x.startswith(DP))
seq=json.loads(d[len(DP):])["sequence"]
o=next(x for x in lines if x.startswith(OP) and json.loads(x[len(OP):])["decision_sequence"]==seq)
parts=[d]+[f"{i:03d}".encode()+b"x"*2044+b"\n" for i in range(126)]+[o]
assert len(parts)==MAX_HISTORY==128
source.write_bytes(b"".join(parts))
s=source.stat();ident=(s.st_dev,s.st_ino)
scope=dict(collector_sha256="a"*64,stream_sha256="b"*64,incarnation_sha256="c"*64)
prev=prev_cp=prev_mp=None
pos=0;measurements=[];setup=0.0
for i,line in enumerate(parts,1):
    manifest=None
    if line.startswith(OP):
        manifest=encode(dict(schema="retention-late-outcomes.v1",incarnation_sha256=scope["incarnation_sha256"],source_sha256=digest(line),members=[dict(sequence=seq,decision_sha256=digest(d[len(DP):-1]),outcome_sha256=digest(line[len(OP):-1]))]))
    claim=encode(dict(schema="retention-source-progress.v1",**scope,start=pos,end=pos+len(line),source_sha256=digest(line),previous_sha256=prev,late_manifest_sha256=digest(manifest) if manifest else None))
    cp=custody(root,claim);mp=custody(root,manifest) if manifest else None
    head=digest(claim)
    t=time.perf_counter()
    r=collect_one(B,db,source,root,cp,head,mp,prev_cp,prev_mp)
    setup+=time.perf_counter()-t
    pos+=len(line)
    assert r["next_offset"]==pos and r["checkpoint_count"]==i
    prev,prev_cp,prev_mp=head,cp,mp
    if i in (64,96,128):
        before=digest(db.read_bytes())
        timings=[]
        for _ in range(2):
            t=time.perf_counter()
            rows,ds,oset=history(B,db,root,head)
            timings.append(time.perf_counter()-t)
            assert len(rows)==i and rows[-1][0]["end"]==pos
            assert set(ds)-oset==({seq} if i<128 else set())
            assert b"".join(row[-1] for row in rows)==source.read_bytes()[:pos]
            assert digest(db.read_bytes())==before
        t=time.perf_counter()
        nxt=capture_next(source,ident,rows)
        capture=time.perf_counter()-t
        assert nxt==(parts[i] if i<128 else None)
        measurements.append(dict(spans=i,accepted_bytes=pos,audit_seconds=timings,
          capture_seconds=capture,journal_bytes=db.stat().st_size,pending=sorted(set(ds)-oset)))
# Capacity refusal from the actual configured rolling history, no cursor mutation.
before=digest(db.read_bytes())
with source.open("ab") as f:f.write(b"capacity refusal\n")
nxt=capture_next(source,ident,rows)
assert nxt==b"capacity refusal\n"
try:next_claim(rows,ds,oset,nxt)
except ValueError as e:assert "continuation cap" in str(e)
else:raise AssertionError("span cap not enforced")
assert digest(db.read_bytes())==before
print(json.dumps(dict(status="PASS",measurements=measurements,setup_publication_seconds=setup,
    cap_refused=True,accepted_spans=128,cross_window_outcome=True,
    journal_sha256=before,byte_capacity_tested=False),sort_keys=True))
