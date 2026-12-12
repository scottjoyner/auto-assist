"""Characterization tests for repo_task_generator._selector.

``_selector`` is the pure task-kind selector used when the repository scanner
turns a changed file into an analysis task. It derives the kind from the first
byte of SHA-256 over the UTF-8 encoding of ``alias:relative_path:commit`` and
indexes into ``TASK_KINDS``. There were no direct tests for this helper on any
ref; these cases pin the observed contract with in-memory inputs only.

The expected values below are recorded literals, not recomputed from the
implementation, so a change to the digest input, encoding or kind ordering is
caught rather than silently followed.
"""

from __future__ import annotations

import pytest

from assistx.repo_task_generator import TASK_KINDS, _selector


def test_selector_is_stable_and_returns_a_declared_kind() -> None:
    args = ("owner", "src/generator.py", "70dc5a4b")

    first = _selector(*args)

    assert first in TASK_KINDS
    assert all(_selector(*args) == first for _ in range(8))


@pytest.mark.parametrize(
    ("alias", "relative_path", "commit", "expected"),
    [
        ("project", "service.py", "abc123", "performance_review"),
        ("owner", "src/generator.py", "70dc5a4b", "security_audit"),
        ("seed", "file.py", "c2", "code_analysis"),
        ("seed", "file.py", "c6", "doc_generation"),
        ("seed", "file.py", "c11", "architecture_review"),
        # UTF-8 inputs are hashed as UTF-8 bytes, not escaped ASCII.
        ("équipe", "café/naïve.py", "café", "architecture_review"),
    ],
)
def test_selector_pins_characterized_outputs(alias: str, relative_path: str, commit: str, expected: str) -> None:
    assert _selector(alias, relative_path, commit) == expected


def test_selector_uses_alias_path_and_commit() -> None:
    alias, relative_path, commit = "owner", "src/generator.py", "70dc5a4b"

    assert _selector(alias, relative_path, commit) == "security_audit"
    assert _selector(alias + "-v2", relative_path, commit) == "test_gap_analysis"
    assert _selector(alias, relative_path + "-v2", commit) == "refactor_suggestion"
    assert _selector(alias, relative_path, commit + "-v2") == "performance_review"


def test_selector_can_reach_every_declared_kind() -> None:
    observed = {_selector("seed", "file.py", f"c{index}") for index in range(64)}

    assert observed == set(TASK_KINDS)
