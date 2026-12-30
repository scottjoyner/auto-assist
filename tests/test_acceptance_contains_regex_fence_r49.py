"""Hermetic regression tests for the untested acceptance predicates.

The only acceptance test anywhere in this repo's refs (``test_acceptance_file_exists_fence.py``)
covers ``_file_exists``. The sibling ``_contains`` and ``_regex`` predicates, and the
``evaluate_acceptance`` dispatch invariants, have no test coverage. These are pure
local-file helpers: no Neo4j, HTTP, service, container or network mount is touched.
All fixtures are synthetic ``tmp_path`` files; no live DB or credential file is read.
"""

from __future__ import annotations

import pytest

from assistx.acceptance import CHECKS, _contains, _regex, evaluate_acceptance

# ---------------------------------------------------------------------------
# registry shape
# ---------------------------------------------------------------------------


def test_checks_registry_is_exactly_the_four_dispatch_keys():
    assert set(CHECKS) == {"file_exists", "contains", "regex", "http_ok"}
    assert CHECKS["contains"] is _contains
    assert CHECKS["regex"] is _regex


# ---------------------------------------------------------------------------
# _contains: substring check, fail-closed
# ---------------------------------------------------------------------------


def test_contains_finds_substring(tmp_path):
    target = tmp_path / "out.txt"
    target.write_text("alpha beta gamma", encoding="utf-8")
    ok, info = _contains({"id": "task-1"}, {"path": str(target), "text": "beta"}, [])
    assert ok is True
    assert info == "text found"


def test_contains_reports_absent_substring(tmp_path):
    target = tmp_path / "out.txt"
    target.write_text("alpha beta gamma", encoding="utf-8")
    ok, info = _contains({"id": "task-1"}, {"path": str(target), "text": "delta"}, [])
    assert ok is False
    assert info == "text not found"


def test_contains_expands_task_id_placeholder(tmp_path):
    target = tmp_path / "task-7.txt"
    target.write_text("needle present", encoding="utf-8")
    templated = str(tmp_path / "{task_id}.txt")
    ok, _ = _contains({"id": "task-7"}, {"path": templated, "text": "needle"}, [])
    assert ok is True


def test_contains_fails_closed_when_path_or_text_missing(tmp_path):
    target = tmp_path / "out.txt"
    target.write_text("needle", encoding="utf-8")
    assert _contains({"id": "t"}, {"text": "needle"}, [])[0] is False
    assert _contains({"id": "t"}, {"path": str(target)}, [])[0] is False


def test_contains_fails_closed_on_unreadable_path(tmp_path):
    # A directory cannot be opened as a text file -> read error -> fail closed.
    ok, info = _contains({"id": "t"}, {"path": str(tmp_path), "text": "needle"}, [])
    assert ok is False
    assert "read error" in info


# ---------------------------------------------------------------------------
# _regex: MULTILINE pattern check, fail-closed
# ---------------------------------------------------------------------------


def test_regex_matches_pattern(tmp_path):
    target = tmp_path / "log.txt"
    target.write_text("first\nsecond\n", encoding="utf-8")
    ok, info = _regex({"id": "t"}, {"path": str(target), "pattern": "se.ond"}, [])
    assert ok is True
    assert info == "pattern matched"


def test_regex_is_multiline(tmp_path):
    """The predicate compiles with re.MULTILINE: ^ anchors each line."""
    target = tmp_path / "log.txt"
    target.write_text("noise\nanchored line\n", encoding="utf-8")
    # Without MULTILINE, ^ could only match at offset 0; with it, line 2 matches.
    ok, _ = _regex({"id": "t"}, {"path": str(target), "pattern": r"^anchored"}, [])
    assert ok is True


def test_regex_reports_no_match(tmp_path):
    target = tmp_path / "log.txt"
    target.write_text("only noise", encoding="utf-8")
    ok, info = _regex({"id": "t"}, {"path": str(target), "pattern": r"^anchored"}, [])
    assert ok is False
    assert info == "no match"


def test_regex_expands_task_id_placeholder(tmp_path):
    target = tmp_path / "42.txt"
    target.write_text("needle", encoding="utf-8")
    templated = str(tmp_path / "{task_id}.txt")
    ok, _ = _regex({"id": "42"}, {"path": templated, "pattern": "needle"}, [])
    assert ok is True


def test_regex_fails_closed_when_path_or_pattern_missing(tmp_path):
    target = tmp_path / "out.txt"
    target.write_text("needle", encoding="utf-8")
    assert _regex({"id": "t"}, {"pattern": "needle"}, [])[0] is False
    assert _regex({"id": "t"}, {"path": str(target)}, [])[0] is False


def test_regex_fails_closed_on_invalid_pattern(tmp_path):
    """A malformed regex must fail closed, not raise."""
    target = tmp_path / "out.txt"
    target.write_text("needle", encoding="utf-8")
    ok, info = _regex({"id": "t"}, {"path": str(target), "pattern": "["}, [])
    assert ok is False
    assert "regex error" in info


# ---------------------------------------------------------------------------
# evaluate_acceptance dispatch invariants (no DB)
# ---------------------------------------------------------------------------


def test_no_acceptance_passes_without_touching_neo():
    # neo=None proves _get_artifacts is not called when no acceptance is set.
    result = evaluate_acceptance(None, {"id": "t"}, "run-1")
    assert result == {
        "passed": True,
        "details": [{"check": "none", "ok": True, "info": "no acceptance specified"}],
    }


def test_unknown_check_type_fails_closed(monkeypatch):
    # Stub the DB-backed artifact lookup so the dispatch stays fully offline.
    monkeypatch.setattr("assistx.acceptance._get_artifacts", lambda neo, run_id: [])
    task = {"id": "t", "acceptance": [{"type": "not_a_real_check", "args": {}}]}
    result = evaluate_acceptance(None, task, "run-1")
    assert result["passed"] is False
    assert result["details"][0] == {
        "check": "not_a_real_check",
        "ok": False,
        "info": "unknown check",
    }
