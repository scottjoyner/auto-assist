"""Bounded continuation of the existing native cursor without a full snapshot."""
import json
import hashlib
import tempfile
import os
import stat
from pathlib import Path
from retention_collector import CAP, DP, OP, is_pin, collect_one, custody, digest, native, parse_claim, require
from retention_pending import object_bytes
from retention_snapshot import encode

MAX_HISTORY = 128
MAX_BYTES = MAX_HISTORY * CAP
SCOPE = ("collector_sha256", "stream_sha256", "incarnation_sha256")


def history(binary, journal, root, head, *, batch_binary_pin=None):
    """Audit exact externally pinned chain and original source custody."""
    root = Path(root)
    require(root.is_dir() and not root.is_symlink(), "private custody root")
    rows, pin = [], head
    while pin is not None:
        require(len(rows) < MAX_HISTORY, "history cap")
        cp, raw = object_bytes(root, pin, 2048)
        c = parse_claim(raw)
        obj, line = object_bytes(root, c["source_sha256"], CAP)
        require(len(line)==c["end"]-c["start"] and line.endswith(b"\n") and line.count(b"\n")==1, "line framing")
        mp = None
        if c["late_manifest_sha256"] is not None:
            mp, _ = object_bytes(root,c["late_manifest_sha256"],32768)
        rows.append((c,cp,pin,obj,mp,line))
        pin=c["previous_sha256"]
    require(bool(rows), "non-genesis head required")
    rows.reverse()
    scope=tuple(rows[-1][0][k] for k in SCOPE)
    pos=0
    decisions,outcomes={},set()
    for c,cp,pin,obj,mp,line in rows:
        require(c["start"]==pos and tuple(c[k] for k in SCOPE)==scope, "history range or scope")
        pos=c["end"]
        require(pos<=MAX_BYTES,"history bytes cap")
        if line.startswith(DP):
            seq=json.loads(line[len(DP):])["sequence"]
            require(seq not in decisions,"duplicate decision")
            decisions[seq]=digest(line[len(DP):-1])
        elif line.startswith(OP):
            seq=json.loads(line[len(OP):])["decision_sequence"]
            require(seq in decisions and seq not in outcomes,"unmatched outcome")
            outcomes.add(seq)
    def check(r):
        require(r["stream_head_sha256"]==head and r["next_offset"]==pos
                and r["checkpoint_count"]==len(rows) and r["completeness_verified"] is False,"head mismatch")
    def read(row,cmd):
        _,cp,pin,obj,mp,_=row
        check(native(binary,journal,cmd,cp,pin,obj,mp or "-"))
    if batch_binary_pin is None:
        read(rows[-1],"journal-retention-read-source-head")
        for row in rows:read(row,"journal-retention-read-source-progress")
        read(rows[-1],"journal-retention-read-source-head")
    else:
        # Explicit version capability; never fall back after a native refusal.
        require(is_pin(batch_binary_pin),"batch binary pin")
        binary=Path(binary).resolve(strict=True)
        with binary.open("rb") as f:
            require(hashlib.file_digest(f,"sha256").hexdigest()==batch_binary_pin,"batch binary digest")
        inputs,want=[],[]
        for c,cp,pin,obj,mp,line in rows:
            _,claim=object_bytes(root,pin,2048)
            binding=None
            if mp is not None:
                _,binding=object_bytes(root,c["late_manifest_sha256"],32768)
            inputs.append(dict(claim=list(claim),claim_sha256=pin,source=list(line),
                               manifest=list(binding) if binding is not None else None))
            kind="decisions" if line.startswith(DP) else "late" if line.startswith(OP) else "ordinary"
            want.append(dict(checkpoint_sha256=pin,source_sha256=c["source_sha256"],
                start=c["start"],end=c["end"],decisions_in_span=int(kind=="decisions"),
                outcomes_in_span=int(kind=="late"),ordinary_lines=int(kind=="ordinary"),disposition=kind))
        packet=encode(dict(schema="retention-source-audit-batch.v1",rows=inputs))
        require(len(packet)<=72*1024*1024,"batch envelope cap")
        with tempfile.NamedTemporaryFile(dir=root,prefix="audit-",suffix=".json") as f:
            f.write(packet);f.flush()
            receipt=native(binary,journal,"journal-retention-audit-source-batch",f.name,head)
        check(receipt)
        require(receipt.get("historical_source_reads")==len(rows)
                and receipt.get("rows")==want
                and type(receipt.get("journal_revision")) is int
                and receipt["journal_revision"]>=0,"batch receipt mismatch")
    return rows,decisions,outcomes


def capture_next(source, identity, rows):
    """Recheck accepted live prefix in bounded reads, then read one next line."""
    fd=os.open(source,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd,"rb") as f:
        a=os.fstat(f.fileno())
        require(stat.S_ISREG(a.st_mode) and (a.st_dev,a.st_ino)==identity,"source identity")
        for c,cp,pin,obj,mp,line in rows:
            require(f.read(len(line))==line,"live accepted prefix changed")
        raw=f.readline(CAP+1)
        b=os.fstat(f.fileno())
    cur=os.stat(source,follow_symlinks=False)
    fields=("st_dev","st_ino","st_size","st_mtime_ns","st_ctime_ns")
    require(all(getattr(a,k)==getattr(b,k)==getattr(cur,k) for k in fields),"source changed")
    require(len(raw)<=CAP,"next line cap")
    return raw if raw.endswith(b"\n") else None


def next_claim(rows,decisions,outcomes,line):
    """Build exact next claim and binding; independent caller supplies approval."""
    c,_,head,_,_,_=rows[-1]
    require(len(rows)<MAX_HISTORY and c["end"]+len(line)<=MAX_BYTES,"continuation cap")
    require(line.endswith(b"\n") and line.count(b"\n")==1 and len(line)<=CAP,"next framing")
    manifest=None
    if line.startswith(DP):
        seq=json.loads(line[len(DP):])["sequence"]
        require(seq not in decisions,"duplicate decision")
    elif line.startswith(OP):
        seq=json.loads(line[len(OP):])["decision_sequence"]
        require(seq in decisions and seq not in outcomes,"unmatched or duplicate outcome")
        manifest=encode(dict(schema="retention-late-outcomes.v1",incarnation_sha256=c["incarnation_sha256"],
          source_sha256=digest(line),members=[dict(sequence=seq,decision_sha256=decisions[seq],
          outcome_sha256=digest(line[len(OP):-1]))]))
    else:
        require(not line.startswith(b"STRATA_RETENTION"),"unknown protocol")
    claim=encode(dict(schema="retention-source-progress.v1",**{k:c[k] for k in SCOPE},
      start=c["end"],end=c["end"]+len(line),source_sha256=digest(line),previous_sha256=head,
      late_manifest_sha256=digest(manifest) if manifest else None))
    return claim,manifest


def advance(binary,journal,source,root,identity,head,expected_successor,*,batch_binary_pin=None):
    rows,decisions,outcomes=history(binary,journal,root,head,batch_binary_pin=batch_binary_pin)
    line=capture_next(source,identity,rows)
    if line is None:
        require(expected_successor is None,"approved next complete line unavailable")
        return dict(status="NO_COMPLETE_LINE",accepted_head=head)
    claim,manifest=next_claim(rows,decisions,outcomes,line)
    require(digest(claim)==expected_successor,"unapproved successor")
    cp=custody(root,claim);mp=custody(root,manifest) if manifest else None
    _,prev,_,_,prev_mp,_=rows[-1]
    r=collect_one(binary,journal,source,root,cp,expected_successor,mp,prev,prev_mp)
    require(r["stream_head_sha256"]==expected_successor,"successor mismatch")
    new,ds,oset=history(binary,journal,root,expected_successor,batch_binary_pin=batch_binary_pin)
    return dict(status="ADVANCED",accepted_head=expected_successor,accepted_bytes=new[-1][0]["end"],
                accepted_spans=len(new),pending_sequences=sorted(set(ds)-oset),execution_authorized=False,
                completeness_verified=False)
