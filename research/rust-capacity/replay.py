"""Replay pinned R001 synthetic fixtures against a separately compiled candidate."""
import argparse
import hashlib
import json
import subprocess
from pathlib import Path

EXPECTED = "7b46071f144491154b90da2bbd05729afa59dc6c364fdfeef29a59fa9ceaf8ef"


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("binary", type=Path)
    p.add_argument("fixtures", type=Path)
    a = p.parse_args()
    raw = a.fixtures.read_bytes()
    if hashlib.sha256(raw).hexdigest() != EXPECTED:
        raise SystemExit("fixture SHA256 mismatch")
    rows = [json.loads(line) for line in raw.splitlines()]
    if len(rows) != 264 or len({r["id"] for r in rows}) != 264:
        raise SystemExit("unexpected fixture count or duplicate ID")
    binary = str(a.binary.resolve())
    data = "".join(json.dumps(r["input"], allow_nan=False) + "\n" for r in rows)
    proc = subprocess.run([binary], input=data, text=True, capture_output=True, timeout=30, check=True)
    answers = [json.loads(x) for x in proc.stdout.splitlines()]
    if len(answers) != len(rows):
        raise SystemExit("unexpected output count")
    failures = [r["id"] for r, actual in zip(rows, answers) if r["expected"] != actual]
    unsafe = [r["id"] for r, actual in zip(rows, answers) if
              actual["admission_policy"]["force_kill"] is not False or
              any(x["executable"] is not False for x in actual["preemption_plan"])]
    repeat = subprocess.run([binary], input=data, text=True, capture_output=True, timeout=30, check=True)
    deterministic = proc.stdout == repeat.stdout
    invalid = [b"not JSON\n", b'{"tasks":[null],"nodes":[],"value_matrix":{}}\n',
               b" " * (1048576 + 1) + b"\n",
               b'{"tasks":[],"nodes":[],"value_matrix":{"entries":[{"loaded":true,"online":true,"tokens_per_second":"NaN"}]}}\n']
    rejected = 0
    for sample in invalid:
        r = subprocess.run([binary], input=sample, capture_output=True, timeout=5)
        rejected += int(r.returncode == 2 and not r.stdout)
    print(json.dumps({"fixture_sha256": EXPECTED, "binary_sha256": hashlib.sha256(a.binary.read_bytes()).hexdigest(),
                      "cases": len(rows), "parity": len(rows)-len(failures), "mismatches": failures,
                      "advisory_violations": unsafe, "deterministic": deterministic,
                      "negative_controls": f"{rejected}/{len(invalid)}"}, sort_keys=True))
    if failures or unsafe or not deterministic or rejected != len(invalid):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
