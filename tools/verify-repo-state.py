#!/usr/bin/env python3
"""verify-repo-state.py -- read-only check that a repo still matches its recorded state.

Refuses to assert anything when the working tree is dirty, and never mutates git.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

NOTES = Path(__file__).resolve().parents[1] / "docs" / "VERIFICATION-NOTES-20261129.md"
HEAD_RE = re.compile(r"^HEAD:\s*([0-9a-f]{40})\s*$", re.M)


def git(*args: str) -> tuple[int, str]:
    r = subprocess.run(["git", "-C", str(Path(__file__).resolve().parents[1]), *args], capture_output=True, text=True, timeout=30)
    return r.returncode, r.stdout.strip()


def recorded_head() -> str | None:
    try:
        m = HEAD_RE.search(NOTES.read_text())
    except OSError:
        return None
    return m.group(1) if m else None


def selftest() -> int:
    cases = [
        ("HEAD: " + "a" * 40 + "\n", "a" * 40),
        ("no header here\n", None),
        ("HEAD: short\n", None),
    ]
    ok = 0
    for text, want in cases:
        m = HEAD_RE.search(text)
        got = m.group(1) if m else None
        print(f"  {'ok  ' if got == want else 'FAIL'} parse({text.strip()[:24]!r}) = {got}")
        ok += got == want
    print(f"selftest: {ok}/{len(cases)}")
    return 0 if ok == len(cases) else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    want = recorded_head()
    if not want:
        print("NO_DATA: no 40-char HEAD recorded in notes")
        return 2
    rc, dirty = git("status", "--porcelain")
    if rc != 0:
        print("NO_DATA: git status failed")
        return 2
    if dirty:
        print("REFUSED: working tree is dirty; state cannot be asserted")
        return 2
    rc, got = git("rev-parse", "HEAD")
    if rc != 0:
        print("NO_DATA: git rev-parse failed")
        return 2
    if got == want:
        verdict = "EXACT"
    else:
        rc_anc, _ = git("merge-base", "--is-ancestor", want, "HEAD")
        verdict = "DESCENDANT" if rc_anc == 0 else "DRIFT"
    print(f"recorded={want} observed={got} verdict={verdict} dirty=0")
    return 0 if verdict in ("EXACT", "DESCENDANT") else 1


if __name__ == "__main__":
    sys.exit(main())
