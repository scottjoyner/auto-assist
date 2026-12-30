"""Hermetic pinning of markdown-fence unwrapping for task-evaluator output."""

import pytest

from assistx.inference_task_evaluators import _strip_markdown_fence, parse_json_object


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('```json\n{"a": 1}\n```', '{"a": 1}'),
        ('```\n{"a": 1}\n```', '{"a": 1}'),
        ('{"a": 1}', '{"a": 1}'),
        ('```json\n  {"a": 1}  \n```\n', '{"a": 1}'),
        ("```json\n```", ""),
        ("```", "```"),
        ("", ""),
        ('  ```json\n{"a": 1}\n```', '  ```json\n{"a": 1}\n```'),
    ],
)
def test_strip_markdown_fence_exact_contract(raw, expected):
    assert _strip_markdown_fence(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        '```json\n{"a": 1, "b": [2]}\n```',
        '```\n{"a": 1, "b": [2]}\n```',
        '{"a": 1, "b": [2]}',
        '  \n```json\n {"a": 1, "b": [2]} \n``` \n',
    ],
)
def test_parse_json_object_accepts_fenced_and_bare(raw):
    assert parse_json_object(raw) == ({"a": 1, "b": [2]}, None)


@pytest.mark.parametrize("raw", ["```json\nnot json\n```", "```json\n```", ""])
def test_parse_json_object_rejects_empty_and_invalid_fence_body(raw):
    parsed, error = parse_json_object(raw)
    assert parsed == {}
    assert error is not None and error.startswith("invalid JSON:")
