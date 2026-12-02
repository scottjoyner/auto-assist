"""Hermetic guards for the fleet-only routing contract in ``assistx.llm.client``.

When no model is positively HOT on the fleet, ``chat``/``stream_chat`` must fail
closed instead of silently falling back to the loopback host endpoint or to a
cold load.  These tests pin that negative contract without network, Neo4j, or a
fleet: every outbound boundary is replaced by an in-process spy.
"""

from __future__ import annotations

import pytest

from assistx.llm import client as llm_client


class _PostSpy:
    """Records every outbound post; any call is a contract violation here."""

    def __init__(self) -> None:
        self.urls: list[str] = []

    def __call__(self, url, **kwargs):
        self.urls.append(url)
        raise AssertionError(f"unexpected outbound post to {url}")


@pytest.fixture
def no_outbound_posts(monkeypatch) -> _PostSpy:
    spy = _PostSpy()
    monkeypatch.setattr(llm_client.requests, "post", spy)
    return spy


@pytest.fixture(autouse=True)
def _permit_synthetic_fixture_effects(monkeypatch):
    """This module pins the *fleet-only routing* fail-closed contract, not the
    global effect-authority gate (which is pinned independently in
    ``test_llm_effect_authority_hold.py``).

    Since ``chat``/``stream_chat`` now call ``_require_effect_authority`` before
    any model selection, neutralize it here so these hermetic tests actually
    reach the routing path they are meant to assert. This is test-local only;
    production source has no grant bypass and the gate stays fully enforced.
    """
    monkeypatch.setattr(
        llm_client, "_require_effect_authority", lambda *_args, **_kwargs: None
    )


def test_chat_fails_closed_with_no_hot_fleet_models(monkeypatch, no_outbound_posts):
    monkeypatch.setattr(llm_client, "_candidate_models", lambda _model=None: [])

    with pytest.raises(RuntimeError, match="No HOT fleet models available") as exc:
        llm_client.chat([{"role": "user", "content": "hi"}])

    # The error explicitly excludes the reserved host endpoint, and nothing
    # was dispatched to localhost (or anywhere else).
    assert "host endpoint excluded" in str(exc.value)
    assert no_outbound_posts.urls == []


def test_chat_never_cold_loads_or_falls_back_to_loopback_without_fleet_urls(monkeypatch, no_outbound_posts):
    monkeypatch.setattr(llm_client, "OPENAI_BASE_URL", "http://127.0.0.1:1234/v1")
    monkeypatch.setattr(llm_client, "_candidate_models", lambda _model=None: ["m1"])
    monkeypatch.setattr(llm_client, "fleet_base_urls_for", lambda _model: [])

    with pytest.raises(RuntimeError, match="No HOT fleet models available"):
        llm_client.chat([{"role": "user", "content": "hi"}], model="m1")

    # A hot candidate must still be skipped when it has no verified fleet URL;
    # the loopback OpenAI/Ollama defaults are never used as a fallback.
    assert no_outbound_posts.urls == []


def test_chat_fails_closed_when_every_candidate_breaker_is_open(monkeypatch, no_outbound_posts):
    monkeypatch.setattr(llm_client, "_candidate_models", lambda _model=None: ["m1", "m2"])
    monkeypatch.setattr(llm_client, "_cb_is_open", lambda _model: True)

    with pytest.raises(RuntimeError, match="No HOT fleet models available"):
        llm_client.chat([{"role": "user", "content": "hi"}])

    assert no_outbound_posts.urls == []


def test_stream_chat_emits_error_without_posting_when_no_hot_model(monkeypatch, no_outbound_posts):
    monkeypatch.setattr(llm_client, "_candidate_models", lambda _model=None: [])
    monkeypatch.setattr(llm_client, "fleet_base_urls_for", lambda _model: [])

    events = list(llm_client.stream_chat([{"role": "user", "content": "hi"}]))

    assert len(events) == 1
    assert events[0]["event"] == "error"
    assert "No hot fleet model available for streaming" in events[0]["data"]["error"]
    assert no_outbound_posts.urls == []
