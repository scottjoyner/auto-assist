#!/usr/bin/env python3
"""Read-only preflight for the docs-only integration-acceptance slice.

This script reads a fixed set of repository files as *text* and prints a compact
table of the four declared invariants recorded in
``docs/INTEGRATION_ACCEPTANCE_20261128.md``:

1. the declared ``pytest-httpx`` pin has not drifted (the first-wave installed
   0.36.2 was recorded but deliberately not applied);
2. the ``langgraph`` import site exists in the orchestrator and is pinned;
3. the ``integration`` marker is registered in ``pytest.ini``;
4. CI's test command excludes integration tests.

It never imports application modules, never invokes pytest, and never writes or
modifies any file.  Exit codes: 0 = all invariants present, 1 = a declared
invariant is missing/mismatched, 2 = a required input file is missing.
"""

from __future__ import annotations

import argparse
import configparser
import re
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path

# Exact repository-relative paths inspected by this preflight.
REQ = "requirements.txt"
REQ_DEV = "requirements-dev.txt"
PYTEST_INI = "pytest.ini"
CI = ".github/workflows/ci.yml"
ORCHESTRATOR = "src/assistx/agents/orchestrator.py"
ACCEPTANCE_DOC = "docs/INTEGRATION_ACCEPTANCE_20261128.md"

REQUIRED_FILES = (REQ, REQ_DEV, PYTEST_INI, CI, ORCHESTRATOR, ACCEPTANCE_DOC)

# Declared values from the acceptance slice.  These are reporting baselines,
# not runtime dependencies; nothing here is installed or executed.
EXPECTED_PYTEST_HTTPX_PIN = "0.34.0"
RECORDED_DRIFT_VERSION = "0.36.2"
NO_PIN_CHANGE_NOTE = "No pin change applied"
EXPECTED_LANGRAPH_IMPORT = "from langgraph.graph import StateGraph, END"
CI_EXCLUSION = '-m "not integration" --ignore=tests/integration'

_PIN_RE = re.compile(r"^\s*pytest-httpx\s*==\s*([^\s#]+)", re.MULTILINE)
_LANGRAPH_PIN_RE = re.compile(r"^\s*langgraph\s*==\s*([^\s#]+)", re.MULTILINE)
_MARKER_RE = re.compile(r"^\s*integration\s*:", re.MULTILINE)
_RUN_RE = re.compile(r"^([ \t]*)(?:-[ \t]+)?run:[ \t]*(.*)$")
_BLOCK_RUN_RE = re.compile(r"^\|[+-]?(?:\s+#.*)?$")


def _is_ci_test_command(line: str) -> bool:
    """Recognize a single direct pytest command, not an echo or comment."""
    try:
        lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        args = list(lexer)
    except ValueError:
        return False
    if not args or args[0] != "pytest":
        return False
    if any(arg and all(ch in lexer.punctuation_chars for ch in arg) for arg in args):
        return False
    markers = [args[i + 1] for i, arg in enumerate(args[:-1]) if arg == "-m"]
    return markers == ["not integration"] and "--ignore=tests/integration" in args


def _ci_test_line(text: str) -> int | None:
    """Conservatively recognize direct run values or literal run-block lines.

    This is a text preflight, not a YAML or shell execution validator.
    Folded/multiline command constructions require separate review.
    """
    block_indent = None
    for number, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if block_indent is not None:
            if indent > block_indent:
                if _is_ci_test_command(stripped):
                    return number
                continue
            block_indent = None
        match = _RUN_RE.match(line)
        if match is None:
            continue
        value = match.group(2)
        if _BLOCK_RUN_RE.fullmatch(value):
            block_indent = indent
        elif _is_ci_test_command(value):
            return number
    return None


@dataclass(frozen=True)
class Row:
    """One declared invariant and the text evidence used to decide it."""

    check: str
    observed: str
    expected: str
    ok: bool


@dataclass(frozen=True)
class Report:
    rows: tuple[Row, ...]
    missing: tuple[str, ...]
    exit_code: int


def _line_of(text: str, needle: str) -> int | None:
    for number, line in enumerate(text.splitlines(), 1):
        if needle in line:
            return number
    return None


def _pin(text: str, pattern: re.Pattern[str]) -> str | None:
    matches = pattern.findall(text)
    return matches[0] if len(matches) == 1 else None


def _read_all(root: Path) -> tuple[dict[str, str], tuple[str, ...]]:
    """Read every required file as UTF-8 text; collect missing paths."""
    texts: dict[str, str] = {}
    missing: list[str] = []
    for relative in REQUIRED_FILES:
        path = root / relative
        try:
            texts[relative] = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            missing.append(relative)
        except (OSError, UnicodeError) as exc:
            # An unreadable file is a hard preflight failure, not an invariant
            # mismatch.  Report it as a missing/unavailable input.
            missing.append(f"{relative} ({exc.__class__.__name__})")
    return texts, tuple(missing)


def check_repo(root: Path) -> Report:
    """Evaluate the four invariants against ``root`` without side effects."""
    root = Path(root)
    texts, missing = _read_all(root)
    if missing:
        return Report(rows=(), missing=missing, exit_code=2)

    dev = texts[REQ_DEV]
    req = texts[REQ]
    ini = texts[PYTEST_INI]
    ci = texts[CI]
    orchestrator = texts[ORCHESTRATOR]
    doc = texts[ACCEPTANCE_DOC]

    declared_pin = _pin(dev, _PIN_RE)
    doc_declares_pin = f"pytest-httpx=={EXPECTED_PYTEST_HTTPX_PIN}" in doc
    drift_recorded = RECORDED_DRIFT_VERSION in doc
    no_change_note = NO_PIN_CHANGE_NOTE in doc
    pin_ok = (
        declared_pin == EXPECTED_PYTEST_HTTPX_PIN
        and doc_declares_pin
        and drift_recorded
        and no_change_note
    )
    pin_row = Row(
        check="pytest-httpx pin vs drift",
        observed=(
            f"declared={declared_pin or 'MISSING'}; "
            f"doc_declared={'yes' if doc_declares_pin else 'no'}; "
            f"drift={RECORDED_DRIFT_VERSION if drift_recorded else 'unrecorded'}; "
            f"pin_change={'none' if no_change_note else 'applied'}"
        ),
        expected=f"pin {EXPECTED_PYTEST_HTTPX_PIN}; no change applied",
        ok=pin_ok,
    )

    import_line = next(
        (
            (number, line.strip())
            for number, line in enumerate(orchestrator.splitlines(), 1)
            if line.strip() == EXPECTED_LANGRAPH_IMPORT
        ),
        None,
    )
    langgraph_pin = _pin(req, _LANGRAPH_PIN_RE)
    langgraph_ok = import_line is not None and langgraph_pin is not None
    if import_line is not None:
        observed = f"orchestrator.py:{import_line[0]} {import_line[1]}; pin={langgraph_pin}"
    else:
        observed = f"import site missing; pin={langgraph_pin or 'MISSING'}"
    import_row = Row(
        check="langgraph import site",
        observed=observed,
        expected=f"{EXPECTED_LANGRAPH_IMPORT} + pin",
        ok=langgraph_ok,
    )

    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(ini)
        marker_text = parser.get("pytest", "markers", fallback="")
        marker_match = (
            _MARKER_RE.search(marker_text)
            if "markers" not in parser.defaults()
            else None
        )
    except configparser.Error:
        marker_match = None
    marker_line = _line_of(ini, "integration:") if marker_match else None
    marker_row = Row(
        check="integration marker",
        observed=(
            f"pytest.ini:{marker_line} integration:"
            if marker_line is not None
            else "pytest.ini: integration marker absent"
        ),
        expected="integration: registered in pytest.ini",
        ok=marker_match is not None,
    )

    ci_line = _ci_test_line(ci)
    ci_row = Row(
        check="CI excludes integration",
        observed=(
            f"ci.yml:{ci_line} {CI_EXCLUSION}"
            if ci_line is not None
            else "ci.yml: non-integration pytest command absent"
        ),
        expected=CI_EXCLUSION,
        ok=ci_line is not None,
    )

    rows = (pin_row, import_row, marker_row, ci_row)
    return Report(
        rows=rows,
        missing=(),
        exit_code=0 if all(row.ok for row in rows) else 1,
    )


def format_table(report: Report, root: Path) -> str:
    """Render the compact human-readable report."""
    lines = [f"integration-acceptance parity preflight: {root}"]
    if report.missing:
        lines.append("MISSING INPUT FILE(S): " + ", ".join(report.missing))
        lines.append("RESULT: exit 2 (cannot evaluate invariants)")
        return "\n".join(lines)

    headers = ("CHECK", "OBSERVED", "EXPECTED", "OK")
    cells = [
        (row.check, row.observed, row.expected, "PASS" if row.ok else "FAIL")
        for row in report.rows
    ]
    widths = [
        min(max(len(header), *(len(cell[i]) for cell in cells)), 64)
        for i, header in enumerate(headers)
    ]
    lines.append("  ".join(header.ljust(widths[i]) for i, header in enumerate(headers)))
    for cell in cells:
        lines.append("  ".join(value.ljust(widths[i]) for i, value in enumerate(cell)))
    passed = sum(row.ok for row in report.rows)
    lines.append(f"RESULT: {passed}/{len(report.rows)} invariants present (exit {report.exit_code})")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="repository root to inspect (default: parent of this script's directory)",
    )
    args = parser.parse_args(argv)
    report = check_repo(args.root)
    print(format_table(report, args.root))
    return report.exit_code


if __name__ == "__main__":
    sys.exit(main())
