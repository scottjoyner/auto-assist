"""Hermetic contract for hermes_agent_adapter._pick_bulk_model.

All selection state is injected via monkeypatch: no router, no model load, no
network, no files. Pins the real rules (fail-closed on empty config, tiny-model
avoidance for corpus_extract, full-list fallback otherwise).
"""
from __future__ import annotations

import pytest

from assistx.agents import hermes_agent_adapter as adapter


def _deterministic_choice(monkeypatch, models):
    monkeypatch.setattr(adapter, "SELFTASK_BULK_MODELS", models)
    # Make random.choice deterministic: always take the first candidate.
    monkeypatch.setattr(adapter.random, "choice", lambda seq: seq[0])


def test_empty_config_fails_closed(monkeypatch):
    monkeypatch.setattr(adapter, "SELFTASK_BULK_MODELS", [])
    for archetype in ("bulk_summarize", "corpus_extract", "unknown_archetype"):
        assert adapter._pick_bulk_model(archetype) is None


def test_corpus_extract_never_picks_a_tiny_model(monkeypatch):
    _deterministic_choice(
        monkeypatch,
        ["local/phi-0.8b", "local/qwen-1.2b", "router/llama-7b"],
    )
    assert adapter._pick_bulk_model("corpus_extract") == "router/llama-7b"


def test_corpus_extract_falls_back_to_configured_model_when_all_tiny(monkeypatch):
    models = ["local/phi-0.8b", "local/qwen-1.2b"]
    _deterministic_choice(monkeypatch, models)
    # No stronger model exists, so the real contract falls back to the full
    # configured list -- but still never invents a model.
    assert adapter._pick_bulk_model("corpus_extract") in models


def test_tiny_detection_is_exact_substring_not_bare_b(monkeypatch):
    _deterministic_choice(
        monkeypatch,
        ["router/llama-3.1-8b-instant", "local/phi-0.8b-special"],
    )
    # "8b" is not the tiny marker "0.8b"; the 8b model is a valid extract pick.
    assert adapter._pick_bulk_model("corpus_extract") == "router/llama-3.1-8b-instant"


def test_non_extract_archetypes_use_the_full_pool(monkeypatch):
    _deterministic_choice(monkeypatch, ["local/phi-0.8b", "router/llama-7b"])
    # Tiny models are allowed for compression/ideation and unknown archetypes.
    assert adapter._pick_bulk_model("bulk_summarize") == "local/phi-0.8b"
    assert adapter._pick_bulk_model("unknown_archetype") == "local/phi-0.8b"
