"""W-23: internal callers use the assistx.llm facade; llm_client stays a wrapper."""

import pytest

from assistx import llm, ollama_llm
from assistx import llm_client as compat
from assistx.agents import llm as agents_llm
from assistx.llm import client as client_mod
from assistx.pipeline import qa_pipeline


class _RecordingClient:
    """Minimal facade stand-in used to assert where callers route requests."""

    def __init__(self):
        self.chat_calls = []
        self.tool_json_calls = []
        self.embed_calls = []
        self.stream_calls = []

    def chat(self, messages, model=None, json_mode=False):
        self.chat_calls.append((messages, model, json_mode))
        return "stub-chat"

    def tool_json(self, messages, model=None):
        self.tool_json_calls.append((messages, model))
        return {"ok": True}

    def embed(self, text):
        self.embed_calls.append(text)
        return [1.0, 2.0]

    def stream_chat(self, messages, model=None, **kwargs):
        self.stream_calls.append((messages, model, kwargs))
        return iter(["delta"])


@pytest.fixture
def recording_client(monkeypatch):
    stub = _RecordingClient()
    monkeypatch.setattr(llm, "_FACADE", stub)
    return stub


def test_get_llm_client_is_a_lazy_singleton(monkeypatch):
    monkeypatch.setattr(llm, "_FACADE", None)
    first = llm.get_llm_client(model="pinned-model", backend="ollama")
    assert first is llm.get_llm_client()
    assert first.model == "pinned-model"
    assert first.backend == "ollama"


def test_llm_client_chat_uses_configured_model(monkeypatch):
    seen = {}

    def fake_chat(messages, model=None, json_mode=False):
        seen.update(messages=messages, model=model, json_mode=json_mode)
        return "ok"

    monkeypatch.setattr(llm, "chat", fake_chat)
    client = llm.LLMClient(model="facade-model")
    assert client.chat([{"role": "user", "content": "hi"}], json_mode=True) == "ok"
    assert seen == {
        "messages": [{"role": "user", "content": "hi"}],
        "model": "facade-model",
        "json_mode": True,
    }


def test_llm_client_tool_json_forwards_model(monkeypatch):
    seen = {}

    def fake_tool_json(messages, model=None):
        seen["model"] = model
        return {"ok": True}

    monkeypatch.setattr(llm, "tool_json", fake_tool_json)
    client = llm.LLMClient(model="facade-model")
    assert client.tool_json([], model="other-model") == {"ok": True}
    assert seen["model"] == "other-model"

    # An explicit model wins; otherwise the client's configured model is used,
    # matching chat() and stream_chat() (a pinned facade must not silently fall
    # back to the process-wide LLM_MODEL).
    assert client.tool_json([]) == {"ok": True}
    assert seen["model"] == "facade-model"


def test_client_tool_json_forwards_model_to_chat(monkeypatch):
    seen = {}

    def fake_chat(messages, model=None, json_mode=False):
        seen.update(model=model, json_mode=json_mode)
        return '{"ok": true}'

    monkeypatch.setattr(client_mod, "chat", fake_chat)
    assert llm.tool_json([], model="routed-model") == {"ok": True}
    assert seen == {"model": "routed-model", "json_mode": True}


def test_compat_wrapper_reexports_facade():
    for name in (
        "chat", "embed", "tool_json", "stream_chat",
        "get_llm_client", "LLMClient", "LLM_MODEL", "LLM_BACKEND",
    ):
        assert getattr(compat, name) is getattr(llm, name)


def test_agents_llm_routes_through_facade(recording_client):
    messages = [{"role": "user", "content": "hi"}]
    assert agents_llm.chat(messages, model="agent-model", json_mode=True) == "stub-chat"
    assert agents_llm.tool_json(messages) == {"ok": True}
    assert agents_llm.tool_json(messages, model="agent-model") == {"ok": True}
    assert recording_client.chat_calls == [(messages, "agent-model", True)]
    assert recording_client.tool_json_calls == [(messages, None), (messages, "agent-model")]


def test_ollama_llm_routes_through_facade(recording_client, monkeypatch):
    class _NoopMetrics:
        def labels(self, **kwargs):
            return self

        def inc(self, amount):
            return None

    monkeypatch.setattr(ollama_llm, "_cache_or_call", lambda key, fn: fn())
    monkeypatch.setattr(ollama_llm, "LLM_TOKENS", _NoopMetrics())

    assert ollama_llm.text_chat("hello").strip() == "stub-chat"
    assert recording_client.chat_calls
    messages, model, json_mode = recording_client.chat_calls[0]
    assert model == ollama_llm._active_model()
    assert json_mode is False
    assert messages[-1] == {"role": "user", "content": "hello"}


def test_qa_pipeline_embed_routes_through_facade(recording_client):
    assert qa_pipeline._embed_text("hello") == [1.0, 2.0]
    assert recording_client.embed_calls == ["hello"]
