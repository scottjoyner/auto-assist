"""Read-only accepted-prefix evidence audit for the bounded retention collector."""
import argparse
import json
from pathlib import Path
from retention_collector import CAP, DP, OP, digest, is_pin, native, pinned, require
from retention_snapshot import MAX_LINES, plan


def object_bytes(root, expected, cap):
    require(is_pin(expected), "object pin")
    p = root / expected
    require(not p.is_symlink(), "custody object must not be symlink")
    return p, pinned(p, expected, cap)


def audit(binary, journal, root, snapshot_pin, collector, stream, incarnation, expected_head):
    """Derive status only from accepted prefix, then independently reread evidence.

    A caller must retain a trusted head and snapshot pin. Cooperating writer must
    be quiescent for audit. This is not a global query or proof of task success.
    """
    root, journal = Path(root), Path(journal)
    require(root.is_dir() and not root.is_symlink(), "private custody root required")
    require(journal.is_file() and not journal.is_symlink(), "existing journal required")
    _, raw = object_bytes(root, snapshot_pin, CAP)
    _, head_bytes = object_bytes(root, expected_head, 2048)
    head = json.loads(head_bytes)
    end = head["end"]
    require(type(end) is int and 0 < end <= len(raw), "accepted range")
    prefix = raw[:end]
    steps, _ = plan(prefix, collector, stream, incarnation)
    require(len(steps) <= MAX_LINES and digest(steps[-1][0]) == expected_head, "head is not exact snapshot prefix")
    rows, outcomes, args_list = {}, {}, []
    for claim, manifest in steps:
        c = json.loads(claim)
        cp, stored = object_bytes(root, digest(claim), 2048)
        require(stored == claim, "claim mismatch")
        obj, line = object_bytes(root, c["source_sha256"], CAP)
        require(line == raw[c["start"]:c["end"]], "source custody mismatch")
        mp = "-"
        if manifest is not None:
            mp, binding = object_bytes(root, digest(manifest), 32768)
            require(binding == manifest, "binding mismatch")
        args_list.append((cp, digest(claim), obj, mp))
        if line.startswith(DP):
            payload = line[len(DP):-1]
            seq = json.loads(payload)["sequence"]
            rows[seq] = digest(payload)
        elif line.startswith(OP):
            payload = line[len(OP):-1]
            seq = json.loads(payload)["decision_sequence"]
            outcomes[seq] = digest(payload)
    def check(receipt):
        require(receipt["stream_head_sha256"] == expected_head and receipt["next_offset"] == end
                and receipt["checkpoint_count"] == len(steps)
                and receipt.get("completeness_verified") is False, "accepted head changed or mismatched")
    check(native(binary,journal,"journal-retention-read-source-head",*args_list[-1]))
    for args in args_list:
        check(native(binary,journal,"journal-retention-read-source-progress",*args))
    check(native(binary,journal,"journal-retention-read-source-head",*args_list[-1]))
    return dict(status="PASS", accepted_head=expected_head, accepted_bytes=end,
                accepted_spans=len(steps), historical_source_reads=len(steps),
                pending_sequences=sorted(set(rows)-set(outcomes)),
                observations=[dict(sequence=i, decision_sha256=rows[i], outcome_sha256=outcomes.get(i),
                    state="reported_outcome" if i in outcomes else "pending_in_accepted_prefix")
                    for i in sorted(rows)], execution_authorized=False, completeness_verified=False)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    for k in ("binary","journal","custody","snapshot-pin","collector","stream","incarnation","expected-head"):
        p.add_argument("--"+k, required=True)
    a=p.parse_args()
    print(json.dumps(audit(a.binary,a.journal,a.custody,a.snapshot_pin,a.collector,a.stream,a.incarnation,a.expected_head),sort_keys=True))


if __name__=="__main__":
    main()
