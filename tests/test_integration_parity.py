"""Tests for the read-only integration-acceptance parity preflight.

Synthetic fixture repositories are built under pytest's ``tmp_path``.  When this
file is run with ``--basetemp`` pointing at the SSD scratch area (as in the
wave-4 verification), every fixture file lives on the SSD and nothing is
written to root or ``/tmp``.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_CHECKER_PATH = _REPO_ROOT / "scripts" / "check_integration_parity.py"


@pytest.fixture
def checker():
    """Load the checker module by path; it has no import side effects."""
    spec = importlib.util.spec_from_file_location("check_integration_parity", _CHECKER_PATH)
    module = importlib.util.module_from_spec(spec)
    # dataclasses resolves postponed annotations via sys.modules, so register
    # the module before executing it.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _valid_files() -> dict[str, str]:
    """Minimal synthetic repo satisfying all four declared invariants."""
    return {
        "requirements.txt": "langgraph==0.2.0\npydantic==2.8.2\n",
        "requirements-dev.txt": "pytest>=8.2.0\npytest-httpx==0.34.0\n",
        "pytest.ini": (
            "[pytest]\n"
            "pythonpath = src\n"
            "testpaths = tests\n"
            "markers =\n"
            "    integration: requires an external service or ephemeral service container\n"
        ),
        ".github/workflows/ci.yml": (
            "name: ci\n"
            "jobs:\n"
            "  unit:\n"
            "    steps:\n"
            "      - name: Run tests\n"
            '        run: pytest -q -m "not integration" --ignore=tests/integration\n'
        ),
        "src/assistx/agents/orchestrator.py": (
            "from __future__ import annotations\n"
            "from langgraph.graph import StateGraph, END\n"
        ),
        "docs/INTEGRATION_ACCEPTANCE_20261128.md": (
            "| 2 | `pytest-httpx` version drift | requirements-dev.txt:3 key "
            "pytest-httpx==0.34.0; first wave installed 0.36.2 |\n"
            "| No pin change applied. Moving 0.34.0 -> 0.36.2 is not safe. |\n"
        ),
    }


def _write_repo(root: Path, files: dict[str, str]) -> Path:
    for relative, text in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def test_all_declared_invariants_present(tmp_path, checker) -> None:
    """Case 1: a clean synthetic tree reports 4/4 PASS and exit 0."""
    root = _write_repo(tmp_path / "valid", _valid_files())
    report = checker.check_repo(root)

    assert report.missing == ()
    assert report.exit_code == 0
    assert [row.ok for row in report.rows] == [True, True, True, True]

    table = checker.format_table(report, root)
    assert "pytest-httpx pin vs drift" in table
    assert "langgraph import site" in table
    assert "integration marker" in table
    assert "CI excludes integration" in table
    assert "4/4 invariants present (exit 0)" in table
    assert "declared=0.34.0" in table
    assert "orchestrator.py:2" in table


def test_mismatch_then_missing_file(tmp_path, checker) -> None:
    """Case 2: drifted invariants exit 1; a missing input file exits 2."""
    files = _valid_files()
    files["requirements-dev.txt"] = files["requirements-dev.txt"].replace(
        "pytest-httpx==0.34.0", "pytest-httpx==0.36.2"
    )
    files["pytest.ini"] = files["pytest.ini"].replace(
        "    integration: requires an external service or ephemeral service container\n", ""
    )
    files[".github/workflows/ci.yml"] = files[".github/workflows/ci.yml"].replace(
        checker.CI_EXCLUSION, "pytest -q"
    )
    files[checker.ORCHESTRATOR] = files[checker.ORCHESTRATOR].replace(
        checker.EXPECTED_LANGRAPH_IMPORT + "\n", ""
    )
    mismatch_root = _write_repo(tmp_path / "mismatch", files)
    mismatch_report = checker.check_repo(mismatch_root)
    assert mismatch_report.missing == ()
    assert mismatch_report.exit_code == 1
    assert [row.ok for row in mismatch_report.rows] == [False, False, False, False]
    assert "0/4 invariants present (exit 1)" in checker.format_table(
        mismatch_report, mismatch_root
    )

    files.pop(checker.REQ_DEV)
    missing_root = _write_repo(tmp_path / "missing", files)
    missing_report = checker.check_repo(missing_root)
    assert missing_report.rows == ()
    assert missing_report.exit_code == 2
    assert checker.REQ_DEV in missing_report.missing
    missing_table = checker.format_table(missing_report, missing_root)
    assert "MISSING INPUT FILE(S): requirements-dev.txt" in missing_table
    assert "exit 2" in missing_table
