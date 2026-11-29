"""Hermetic coverage for the pure text helpers in ``assistx.pipeline_summarize``.

``chunk_texts``, ``infer_acceptance`` and ``locate_quote`` are used to split
transcript text, infer fallback acceptance checks, and ground summary bullets
on exact transcript spans. They are pure (no Neo4j, LLM, or network), so the
tests below use only in-memory strings and dicts.
"""
from __future__ import annotations

from assistx.pipeline_summarize import chunk_texts, infer_acceptance, locate_quote


def test_chunk_texts_joins_until_limit_and_preserves_oversize_rows() -> None:
    assert chunk_texts([]) == []

    assert chunk_texts(["alpha", "beta"], max_chars=20) == ["alpha\nbeta"]
    assert chunk_texts(["alpha", "beta"], max_chars=9) == ["alpha", "beta"]

    # An individual row larger than the limit is kept intact rather than split.
    assert chunk_texts(["x" * 50, "tail"], max_chars=10) == ["x" * 50, "tail"]
    # Leading blank rows must not inject an empty chunk or a stray separator.
    assert chunk_texts(["", "alpha"], max_chars=10) == ["alpha"]


def test_infer_acceptance_returns_none_without_recognized_keywords() -> None:
    assert infer_acceptance({}) is None
    assert infer_acceptance({"title": "Review item", "description": "triage"}) is None


def test_infer_acceptance_is_case_insensitive_and_fans_out_by_family() -> None:
    assert infer_acceptance({"title": "DRAFT"}) == [
        {"type": "file_exists", "args": {"path": "artifacts/{task_id}/output.txt"}}
    ]
    assert infer_acceptance({"title": "publish API endpoint"}) == [
        {"type": "http_ok", "args": {"url": "https://example.com/replace-with-real"}}
    ]

    checks = infer_acceptance(
        {"title": "Generate and publish the SUMMARY report"}
    )
    assert [check["type"] for check in checks] == [
        "file_exists",
        "contains",
        "http_ok",
    ]
    assert checks[1]["args"] == {
        "path": "artifacts/{task_id}/output.txt",
        "text": "Summary",
    }


def test_locate_quote_exact_and_trimmed_matches() -> None:
    source = "Alpha beta gamma"

    assert locate_quote(source, "") is None
    assert locate_quote(source, "beta") == (6, 10)
    assert locate_quote(source, "  beta  ") == (6, 10)
    assert locate_quote(source, "not in source") is None


def test_locate_quote_falls_back_to_prefix_then_fuzzy_window() -> None:
    # Long quote whose leading 40 characters are present but whose tail is not:
    # the helper anchors on that prefix instead of returning no evidence.
    source = "prefix " + "A" * 40 + " suffix"
    assert locate_quote(source, "A" * 40 + " missing tail") == (7, 47)

    # With no usable prefix, a close-enough window still grounds the quote,
    # and the returned span points into the original source text.
    repeated = "The quick brown fox jumps over the lazy dog. " * 5
    start, end = locate_quote(repeated, "Teh quick brown fox jumps over the lazy dog. xyz")
    assert start == 0
    assert end - start == 60
    assert "quick brown fox" in repeated[start:end]
