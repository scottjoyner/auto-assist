"""Hermetic discovery-contract tests for find_md_files() in sync_docs_to_neo4j.py.

The module is loaded by path and the helper is exercised only against pytest's
tmp_path tree. No Neo4j, Bolt, Docker, network, or real-vault access is used.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

_MODULE = Path(__file__).resolve().parents[1] / "scripts" / "sync_docs_to_neo4j.py"
_SPEC = importlib.util.spec_from_file_location("sync_docs_under_test", _MODULE)
assert _SPEC and _SPEC.loader
sync_docs = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(sync_docs)


def _tree(root: Path, relative_paths) -> None:
    for rel in relative_paths:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x", encoding="utf-8")


def _relative_set(root: Path, paths) -> set[str]:
    return {str(path.relative_to(root)) for path in paths}


def test_extension_match_is_case_sensitive_dot_md_only(tmp_path):
    """Only a lowercase '.md' suffix matches; markdown/uppercase/backup do not."""
    _tree(
        tmp_path,
        [
            "README.md",
            "a.md",
            "notes.markdown",
            "UPPER.MD",
            "report.md.bak",
            "plain.txt",
        ],
    )
    assert _relative_set(tmp_path, sync_docs.find_md_files(str(tmp_path))) == {
        "README.md",
        "a.md",
    }


def test_recurses_into_nested_directories(tmp_path):
    _tree(tmp_path, ["top.md", "sub/nested.md", "sub/deep/leaf.md"])
    assert _relative_set(tmp_path, sync_docs.find_md_files(str(tmp_path))) == {
        "top.md",
        "sub/nested.md",
        "sub/deep/leaf.md",
    }


def test_excludes_known_directories_at_any_depth(tmp_path):
    """venv/.venv/node_modules/__pycache__/.git are pruned from the walk."""
    _tree(
        tmp_path,
        [
            "keep.md",
            "sub/keep2.md",
            "venv/skip.md",
            ".venv/skip.md",
            "node_modules/skip.md",
            "__pycache__/skip.md",
            ".git/skip.md",
            "sub/nested/venv/skip.md",
            "sub/nested/node_modules/skip.md",
        ],
    )
    assert _relative_set(tmp_path, sync_docs.find_md_files(str(tmp_path))) == {
        "keep.md",
        "sub/keep2.md",
    }


def test_missing_directory_returns_empty_list(tmp_path):
    """os.walk on a non-existent path yields nothing, so the helper returns []."""
    assert sync_docs.find_md_files(str(tmp_path / "no-such-dir")) == []


def test_results_are_path_objects_order_compared_as_set(tmp_path):
    """Helper returns pathlib.Path in raw os.walk order; it applies no sorting.

    Comparing as a set (and asserting the sorted view) pins the discovered set
    without asserting an ordering guarantee the helper does not make.
    """
    _tree(tmp_path, ["b.md", "a.md", "sub/c.md"])
    found = sync_docs.find_md_files(str(tmp_path))
    assert all(isinstance(path, Path) for path in found)
    assert sorted(str(path.relative_to(tmp_path)) for path in found) == [
        "a.md",
        "b.md",
        "sub/c.md",
    ]
