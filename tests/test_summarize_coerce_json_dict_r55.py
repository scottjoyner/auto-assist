"""Hermetic offline tests for ``_coerce_json_dict`` in
``src/scripts/summarize_from_segments.py``.

The nominated target, ``summarize_from_segments.run_acceptance``, is byte-identical
to the dispatcher already covered by ``test_approve_acceptance_dispatch_r52.py``
(same registry, same fail-closed result dicts), so this slice pins a different,
genuinely uncovered pure helper instead. ``_coerce_json_dict`` is the shared
"robust JSON" normalizer used after every Ollama call: it strips markdown fences,
accepts a bare JSON object, extracts a braced object out of surrounding prose,
and otherwise fails closed to ``{}``. It does no I/O: no Neo4j, HTTP, artifact
dir, disk or network is touched. The module is loaded by exact file path with the
stdlib only; conftest is bypassed for the narrow run.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_MODULE_PATH = (
    Path(__file__).resolve().parents[1] / "src" / "scripts" / "summarize_from_segments.py"
)


def _load_module():
    spec = importlib.util.spec_from_file_location("summarize_from_segments_r55", _MODULE_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def coerce():
    return _load_module()._coerce_json_dict


def test_empty_or_none_returns_empty_dict(coerce):
    assert coerce("") == {}
    assert coerce(None) == {}
    assert coerce("   \n  ") == {}


def test_plain_json_object_roundtrips(coerce):
    obj = {"summary": "hello", "bullets": ["one", "two"]}
    assert coerce('{"summary": "hello", "bullets": ["one", "two"]}') == obj


def test_markdown_json_fence_is_stripped_case_insensitively(coerce):
    inner = '{"a": 1, "b": [true, null]}'
    assert coerce(f"```json\n{inner}\n```") == {"a": 1, "b": [True, None]}
    assert coerce(f"```JSON\n{inner}\n```") == {"a": 1, "b": [True, None]}
    assert coerce(f"  ```\n{inner}\n```  ") == {"a": 1, "b": [True, None]}


def test_braced_object_in_prose_is_extracted(coerce):
    assert coerce('Here is the result: {"answer": 42} hope it helps') == {"answer": 42}
    assert coerce('prefix {"k": {"nested": 2}} suffix') == {"k": {"nested": 2}}


def test_nested_object_and_unicode_are_preserved(coerce):
    obj = {"title": "caf\u00e9 \u2014 \u4e2d\u6587", "items": [{"n": 1}, {"n": 2}]}
    import json

    assert coerce(json.dumps(obj, ensure_ascii=False)) == obj


def test_non_dict_json_fails_closed(coerce):
    assert coerce("[1, 2, 3]") == {}
    assert coerce("42") == {}
    assert coerce('"just a string"') == {}
    assert coerce("true") == {}


def test_malformed_or_brace_free_text_fails_closed(coerce):
    assert coerce('{"a": }') == {}
    assert coerce("{not valid json}") == {}
    assert coerce("no braces here at all") == {}
    assert coerce("```json\nnot json\n```") == {}
