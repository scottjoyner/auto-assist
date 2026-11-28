"""W-23: structured-output calls stay on the facade and fail closed.

``tool_json`` is how the analyst/engineer agents request machine-readable LLM
answers.  The facade migration added model forwarding, but nothing asserted
what happens with a facade pinned to a non-default model, or with malformed
provider output.  All HTTP here is replaced with a recorder/fake; no network.
"""

import json

import pytest

from assistx import llm
from assistx.agents import llm as agents_llm
from assistx.llm import client as client_mod


def _record_chat(monkeypatch, raw):
    """Replace the transport, returning ``raw`` and capturing chat arguments."""
    seen = {}

    def fake_chat(messages, model=None, json_mode=False):
        seen.update(messages=messages, model=model, json_mode=json_mode)
        return raw

    monkeypatch.setattr(client_mod, "chat", fake_chat)
    return seen


# --------------------------------------------------------------------------- #
# underlying client: parsing / fail-closed behavior
# --------------------------------------------------------------------------- #
def test_tool_json_parses_clean_json_and_requests_json_mode(monkeypatch):
    seen = _record_chat(monkeypatch, '{"answer": 42, "items": [1, 2]}')
    messages = [{"role": "user", "content": "give me json"}]

    assert client_mod.tool_json(messages, model="pinned-model") == {"answer": 42, "items": [1, 2]}
    assert seen == {"messages": messages, "model": "pinned-model", "json_mode": True}


def test_tool_json_recovers_json_embedded_in_fenced_prose(monkeypatch):
    """Providers frequently wrap JSON in prose/code fences; salvage the object."""
    _record_chat(monkeypatch, 'Sure:\n```json\n{"ok": true, "n": 1}\n```\nHope that helps.')
    assert client_mod.tool_json([], model="m") == {"ok": True, "n": 1}


@pytest.mark.parametrize(
    "raw",
    [
        "no json here",  # nothing to salvage
        "",  # empty success-shaped reply
        '{"broken": ',  # opening brace, no closing brace
        '{"a": 1} trailing junk }',  # extra brace widens the slice into invalid JSON
    ],
)
def test_tool_json_fails_closed_on_malformed_output(monkeypatch, raw):
    _record_chat(monkeypatch, raw)
    with pytest.raises(json.JSONDecodeError):
        client_mod.tool_json([], model="m")


def test_tool_json_propagates_provider_failure(monkeypatch):
    """A hard upstream failure must not be turned into a usable empty object."""

    def boom(messages, model=None, json_mode=False):
        raise RuntimeError("no HOT fleet models available")

    monkeypatch.setattr(client_mod, "chat", boom)
    with pytest.raises(RuntimeError, match="no HOT fleet models"):
        client_mod.tool_json([], model="m")


# --------------------------------------------------------------------------- #
# facade: a pinned model applies to every verb, including structured output
# --------------------------------------------------------------------------- #
@pytest.fixture
def recorded_facade_tool_json(monkeypatch):
    seen = {}

    def fake_tool_json(messages, model=None):
        seen.update(messages=messages, model=model)
        return {"ok": True}

    monkeypatch.setattr(llm, "tool_json", fake_tool_json)
    return seen


def test_llmclient_tool_json_uses_pinned_model_without_override(recorded_facade_tool_json):
    messages = [{"role": "user", "content": "json please"}]

    assert llm.LLMClient(model="pinned-model").tool_json(messages) == {"ok": True}
    assert recorded_facade_tool_json == {"messages": messages, "model": "pinned-model"}


def test_llmclient_tool_json_explicit_model_overrides_pinned(recorded_facade_tool_json):
    assert llm.LLMClient(model="pinned-model").tool_json([], model="override") == {"ok": True}
    assert recorded_facade_tool_json == {"messages": [], "model": "override"}


def test_agent_tool_json_inherits_the_shared_facade_model(monkeypatch, recorded_facade_tool_json):
    monkeypatch.setattr(llm, "_FACADE", llm.LLMClient(model="facade-model"))
    messages = [{"role": "user", "content": "json please"}]

    assert agents_llm.tool_json(messages) == {"ok": True}
    assert recorded_facade_tool_json == {"messages": messages, "model": "facade-model"}
