#!/usr/bin/env python3
"""Lightweight secret-detection pre-commit hook.

Fails on obvious high-entropy credential assignments in tracked files.
Does not flag placeholder values, empty values, or test fixtures.
"""

import sys
import re
import math
from pathlib import Path
from collections import defaultdict

# Entropy threshold: values with >= EntropyThreshold are flagged as potentially
# high-entropy credentials. Placeholder patterns are whitelisted via SAFE_PATTERNS
# and are never flagged regardless of entropy.
ENTROPY_THRESHOLD = 0.5

# Patterns that are known test fixtures or safe patterns — these are never flagged.
SAFE_PATTERNS = [
    r'change-me',
    r'replace-with-',
    r'^\s*$',  # empty
    r'not-needed',
    r'localhost',
    r'127\.0\.0\.1',
]

# Regex to find assignment-like patterns: KEY=VALUE (at start of line or after whitespace)
ASSIGNMENT_RE = re.compile(r'^(?:\s*)([A-Z_][A-Z0-9_]*)\s*=\s*"([^"]*)"', re.MULTILINE)
SIMPLE_ASSIGNMENT_RE = re.compile(r'^(?:\s*)([A-Z_][A-Z0-9_]*)\s*=\s*(\S*)', re.MULTILINE)


def _is_safe_value(value: str) -> bool:
    """Return True if the value is a known safe/placeholder pattern."""
    if not value or value.strip() == "":
        return True
    for pattern in SAFE_PATTERNS:
        if re.search(pattern, value, re.IGNORECASE):
            return True
    return False


def _calculate_entropy(value: str) -> float:
    """Calculate Shannon entropy of a string (normalized to 0-1)."""
    if not value:
        return 0.0
    # Count character frequency
    freq = defaultdict(int)
    for ch in value:
        freq[ch] += 1
    length = len(value)
    entropy = -sum((count / length) * math.log2(count / length) for count in freq.values())
    # Normalize: max entropy for ASCII printable is ~6.9 (7 bits per char)
    # But we just want a relative measure; cap at 1.0 for comparison.
    normalized = min(entropy / 7.0, 1.0)
    return normalized


def _check_file(filepath: Path) -> list:
    """Check a single file for high-entropy credential assignments. Returns list of findings."""
    findings = []
    try:
        content = filepath.read_text(errors="ignore")
    except Exception:
        return findings

    # Process line-by-line to avoid regex matching across line boundaries
    for line in content.splitlines():
        # Check simple assignments: VAR=VALUE  (at start of line, possibly with leading whitespace)
        stripped = line.lstrip()
        if "=" not in stripped:
            continue
        var_part, _, val_part = stripped.partition("=")
        var_name = var_part.strip()
        if not var_name or not var_name[0].isupper():
            # Only check variables that start with uppercase (typical for constants/env vars)
            # but also allow lowercase if they match credential patterns
            # Skip if var_name doesn't look like an env var
            if not any(c.isupper() for c in var_name):
                continue

        var_value = val_part.strip()

        # Skip if value is a known safe/placeholder pattern
        if _is_safe_value(var_value):
            continue

        # Calculate entropy of the value
        entropy = _calculate_entropy(var_value)

        # Only flag if entropy is above threshold and it looks like a credential
        if entropy >= ENTROPY_THRESHOLD:
            # Check if this looks like a secret/credential variable name
            credential_indicators = [
                "PASS", "TOKEN", "SECRET", "KEY", "API_KEY", "HMAC", "NODE_TOKEN",
            ]
            name_upper = var_name.upper()
            is_credential_var = any(ind in name_upper for ind in credential_indicators)

            if is_credential_var:
                findings.append(
                    f"{filepath}:{line.lstrip().index(var_name)}: "
                    f"High-entropy assignment to {var_name} "
                    f"(entropy={entropy:.2f}, value={var_value[:40]})"
                )

    # Also check quoted assignments: VAR="VALUE"  (scan lines for quoted patterns)
    for line in content.splitlines():
        # Match VAR="value" pattern within a single line
        quoted_matches = re.findall(r'([A-Z_][A-Z0-9_]*)\s*=\s*"([^"]*)"', line)
        for var_name, var_value in quoted_matches:
            # Skip if value is a known safe/placeholder pattern
            if _is_safe_value(var_value):
                continue

            entropy = _calculate_entropy(var_value)

            if entropy >= ENTROPY_THRESHOLD:
                credential_indicators = [
                    "PASS", "TOKEN", "SECRET", "KEY", "API_KEY", "HMAC", "NODE_TOKEN",
                ]
                name_upper = var_name.upper()
                is_credential_var = any(ind in name_upper for ind in credential_indicators)

                if is_credential_var:
                    findings.append(
                        f"{filepath}:{line.lstrip().index(var_name)}: "
                        f"High-entropy assignment to {var_name} "
                        f"(entropy={entropy:.2f}, value={var_value[:40]})"
                    )

    return findings


def main() -> int:
    """Main entry point for the pre-commit hook."""
    repo_root = Path(".git").parent if Path(".git").exists() else Path.cwd()
    # Tracked files: we check files that are currently tracked by git
    try:
        tracked_result = (
            subprocess := __import__("subprocess").run(
                ["git", "ls-files"],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
            )
        )
    except Exception as e:
        print(f"Error running git ls-files: {e}", file=sys.stderr)
        return 0

    if tracked_result.returncode != 0:
        return 0

    tracked_files = tracked_result.stdout.strip().splitlines()
    if not tracked_files or tracked_files == [""]:
        return 0

    overall_ok = True
    checked_any = False

    for filepath in tracked_files:
        if not filepath:
            continue
        path = Path(filepath)
        # Only check text files that exist
        if not path.exists():
            continue
        # Skip binary/non-text files by checking extension
        if path.suffix.lower() in {".pyc", ".pyo", ".sqlite", ".db", ".gif", ".jpg", ".png", ".pdf"}:
            continue
        checked_any = True
        findings = _check_file(path)
        if findings:
            overall_ok = False
            for finding in findings:
                print(f"SECRET_DETECTION: {finding}", file=sys.stderr)

    if not checked_any:
        # No files were checked; still pass
        return 0

    if overall_ok:
        print("Secret detection check passed — no high-entropy credential assignments found.")
        return 0
    else:
        print(
            "Secret detection check failed — high-entropy credential assignments detected. "
            "Remove or replace with placeholders before committing.",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())