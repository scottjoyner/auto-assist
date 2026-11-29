"""Focused, hermetic coverage for the small cache and trace-context helpers."""

from __future__ import annotations

import pytest
from fastapi import Request

from assistx import cache as cache_mod
from assistx.tracing_utils import inject_trace_headers, set_trace_context, trace_id_var


@pytest.fixture
def isolated_cache(tmp_path, monkeypatch):
    """Point the cache at a throwaway sqlite file so tests never touch the real cache."""
    monkeypatch.setattr(cache_mod.settings, "cache_path", str(tmp_path / "cache.sqlite"))
    return cache_mod


@pytest.fixture
def reset_trace_id():
    token = trace_id_var.set("")
    yield
    trace_id_var.reset(token)


def _request(headers: dict[str, str]) -> Request:
    scope = {"type": "http", "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()]}
    return Request(scope)


def test_make_key_is_deterministic_and_scoped(isolated_cache):
    key = isolated_cache.make_key("m", "p", "text")
    assert key == isolated_cache.make_key("m", "p", "text")
    assert key.startswith("text:m:")
    assert isolated_cache.make_key("m", "p", "embed") != key
    assert isolated_cache.make_key("m", "other", "text") != key
    assert isolated_cache.make_key("other", "p", "text") != key


def test_cache_roundtrip_and_miss(isolated_cache):
    assert isolated_cache.cache_get("missing") is None
    isolated_cache.cache_set("k", "value")
    assert isolated_cache.cache_get("k") == "value"
    isolated_cache.cache_set("k", "updated")
    assert isolated_cache.cache_get("k") == "updated"


def test_set_trace_context_prefers_trace_id(reset_trace_id):
    set_trace_context(_request({"X-Trace-ID": "trace-1", "X-Correlation-ID": "corr-1"}))
    assert inject_trace_headers()["X-Trace-ID"] == "trace-1"


def test_set_trace_context_falls_back_to_correlation_id(reset_trace_id):
    set_trace_context(_request({"X-Correlation-ID": "corr-2"}))
    assert inject_trace_headers()["X-Trace-ID"] == "corr-2"


def test_set_trace_context_empty_when_no_headers(reset_trace_id):
    set_trace_context(_request({}))
    assert "X-Trace-ID" not in inject_trace_headers()


def test_inject_trace_headers_preserves_caller_value_and_does_not_mutate(reset_trace_id):
    trace_id_var.set("active")
    provided = {"X-Custom": "v", "X-Trace-ID": "caller-wins"}
    assert inject_trace_headers(provided) == {"X-Custom": "v", "X-Trace-ID": "caller-wins"}
    assert provided == {"X-Custom": "v", "X-Trace-ID": "caller-wins"}
