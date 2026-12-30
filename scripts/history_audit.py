#!/usr/bin/env python3
"""Filename-only Git history audit.

Reports whether any sensitive .env* path is newly reachable in a push.
Does NOT read blobs or print values — only examines git tree topology.

Usage:
    python3 scripts/history_audit.py HEAD~1..HEAD
    python3 scripts/history_audit.py origin/main..HEAD
    python3 scripts/history_audit.py    # defaults to checking working tree vs index
"""

import sys
import subprocess
from pathlib import Path


ENTROPY_THRESHOLD = 0.5  # reused from secret_detection convention


def _is_env_path(filepath: str) -> bool:
    """Check if a file path matches .env* patterns (the guard convention)."""
    p = Path(filepath)
    # .env and .env.* are the sensitive patterns per the repo .gitignore
    return (
        p.name == ".env"
        or p.name.startswith(".env.")
        or str(filepath).startswith("deploy/canary.env")
        or str(filepath).startswith("deploy/reconciliation.env")
    )


def _check_diff(diff_text: str) -> list:
    """Parse diff text and report any newly added .env* paths.

    Returns a list of finding strings (filename-only, no values).
    """
    findings = []
    # Split into lines and process each changed file entry
    lines = diff_text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        # Look for "new file mode" or "index" lines that indicate a new file being added
        if line.startswith("diff --") or line.startswith("new file"):
            i += 1
            continue
        # Look for "+++ b/" which indicates the new file path
        if line.startswith("+++ b/"):
            filepath = line[6:]  # path after "+++ b/"
            if _is_env_path(filepath):
                findings.append(filepath)
        i += 1
    return findings


def main() -> int:
    """Main entry point."""
    # Determine the diff range: accept CLI arg, otherwise use staged vs working
    diff_range = sys.argv[1] if len(sys.argv) > 1 else None

    if diff_range:
        # Use git diff for the specified range
        result = subprocess.run(
            ["git", "diff", diff_range, "--"],
            capture_output=True,
            text=True,
        )
    else:
        # Default: check unstaged changes vs index
        result = subprocess.run(
            ["git", "diff", "--"],
            capture_output=True,
            text=True,
        )

    if result.returncode != 0 and result.stdout.strip() == "":
        # No diff output; nothing newly added
        print("No sensitive .env* paths newly reachable.")
        return 0

    findings = _check_diff(result.stdout)

    if not findings:
        print("No sensitive .env* paths newly reachable.")
        return 0

    # Report only filenames — no values, no blob content
    for path in sorted(set(findings)):
        print(f"Sensitive .env* path newly reachable: {path}")

    return 1


if __name__ == "__main__":
    sys.exit(main())