"""Deterministic bounded claim generation for a caller-pinned source snapshot.

Uses the existing file-fed collector and native cursor; no new database.
Explicit one-step authorization, no autonomous scheduling or live log tailing.
"""
import argparse
import json
from pathlib import Path
from retention_collector import CAP, DP, OP, custody, collect_one, digest, is_pin, pinned, require

MAX_LINES = 64

def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()

def plan(raw, collector, stream, incarnation):
    require(all(is_pin(x) for x in (collector, stream, incarnation)), "scope pins")
    require(0 < len(raw) <= CAP and raw.endswith(b"\n"), "snapshot framing")
    lines = raw.split(b"\n")[:-1]
    require(len(lines) <= MAX_LINES, "snapshot line cap")
    decisions, outcomes, steps = {}, set(), []
    offset, previous = 0, None
    for body in lines:
        line = body + b"\n"
        manifest = None
        if body.startswith(DP):
            payload = body[len(DP):]
            require(len(payload) <= 2048, "decision cap")
            d = json.loads(payload)
            seq = d["sequence"]
            require(type(seq) is int and 0 < seq < 2**64 and seq not in decisions, "duplicate or invalid decision")
            decisions[seq] = digest(payload)
        elif body.startswith(OP):
            payload = body[len(OP):]
            require(len(payload) <= 2048, "outcome cap")
            o = json.loads(payload)
            seq = o["decision_sequence"]
            require(type(seq) is int and seq in decisions and seq not in outcomes, "unmatched or duplicate outcome")
            outcomes.add(seq)
            manifest = encode(dict(schema="retention-late-outcomes.v1", incarnation_sha256=incarnation,
                source_sha256=digest(line), members=[dict(sequence=seq, decision_sha256=decisions[seq],
                outcome_sha256=digest(payload))]))
        else:
            require(not body.startswith(b"STRATA_RETENTION"), "unknown protocol marker")
        claim = encode(dict(schema="retention-source-progress.v1", collector_sha256=collector,
            stream_sha256=stream, incarnation_sha256=incarnation, start=offset, end=offset+len(line),
            source_sha256=digest(line), previous_sha256=previous,
            late_manifest_sha256=digest(manifest) if manifest is not None else None))
        steps.append((claim,manifest))
        previous=digest(claim)
        offset+=len(line)
    return steps, sorted(set(decisions)-outcomes)

def apply(binary,journal,source,root,snapshot_pin,collector,stream,incarnation,index,expected_previous):
    raw=pinned(source,snapshot_pin,CAP)
    steps,pending=plan(raw,collector,stream,incarnation)
    require(type(index) is int and 0<=index<len(steps), "step index")
    claim,manifest=steps[index]
    expected=digest(steps[index-1][0]) if index else None
    require(expected_previous==expected, "external predecessor mismatch")
    # Persist exact planned claims and source snapshot, not a second cursor.
    custody(root,raw)
    cp=custody(root,claim)
    mp=custody(root,manifest) if manifest is not None else None
    prev_cp=prev_mp=None
    if index:
        prev,prev_m=steps[index-1]
        prev_cp=custody(root,prev)
        prev_mp=custody(root,prev_m) if prev_m is not None else None
    receipt=collect_one(binary,journal,source,root,cp,digest(claim),mp,prev_cp,prev_mp)
    require(receipt["stream_head_sha256"]==digest(claim), "native head mismatch")
    return dict(receipt=receipt, snapshot_sha256=snapshot_pin, plan_steps=len(steps),
                pending_sequences_in_snapshot=pending, pending_is_economic_completion=False)

def main():
    p=argparse.ArgumentParser(description=__doc__)
    for k in ("binary","journal","source","custody","snapshot-pin","collector","stream","incarnation","previous"):
        p.add_argument("--"+k,required=True)
    p.add_argument("--index",type=int,required=True)
    a=p.parse_args()
    result=apply(a.binary,a.journal,a.source,a.custody,a.snapshot_pin,a.collector,a.stream,a.incarnation,a.index,
                 None if a.previous=="genesis" else a.previous)
    print(json.dumps(result,sort_keys=True))

if __name__=="__main__":
    main()
