"""Unified LLM client facade (W-23).

Canonical LLM client for the repo.  All internal callers (``agents/llm.py``,
``ollama_llm.py``, ``pipeline/qa_pipeline.py`` and the streaming API route)
go through ``get_llm_client()``; ``assistx.llm_client`` remains as a
backward-compatible wrapper for external imports.  ``draft_model.py`` is not a
second chat client: it targets a separately configured draft endpoint.

The HTTP state (circuit breakers, fleet routing, session/circuit state) lives
in :mod:`assistx.llm.client`; :class:`LLMClient` is the object facade over it.
The module-level functions are re-exported so the compatibility wrapper keeps
working.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Iterator, List, Optional

from .client import (  # noqa: F401 — backward-compatible re-exports
    chat,
    embed,
    tool_json,
    stream_chat,
    LLM_BACKEND,
    LLM_MODEL,
    OPENAI_BASE_URL,
    OPENAI_API_KEY,
    OLLAMA_HOST,
    EMBED_MODEL,
    _candidate_models,
)

logger = logging.getLogger(__name__)


class LLMClient:
    """Thin object facade over the module-level chat/embed functions.

    State stays in :mod:`assistx.llm.client` (it is shared process-wide); this
    class is the single entry point callers use to reach it.
    """

    def __init__(self, model: Optional[str] = None, backend: Optional[str] = None):
        self.model = model or LLM_MODEL
        self.backend = backend or LLM_BACKEND

    def chat(
        self,
        messages: List[Dict[str, str]],
        model: Optional[str] = None,
        json_mode: bool = False,
    ) -> str:
        return chat(messages, model=model or self.model, json_mode=json_mode)

    def tool_json(self, messages: List[Dict[str, str]], model: Optional[str] = None) -> Dict[str, Any]:
        return tool_json(messages, model=model or self.model)

    def embed(self, text: str) -> Optional[List[float]]:
        return embed(text)

    def stream_chat(
        self,
        messages: List[Dict[str, str]],
        model: Optional[str] = None,
        **kwargs: Any,
    ) -> Iterator[str]:
        return stream_chat(messages, model=model or self.model, **kwargs)


_FACADE: Optional[LLMClient] = None


def get_llm_client(model: Optional[str] = None, backend: Optional[str] = None) -> LLMClient:
    """Return the shared ``LLMClient`` facade (lazy singleton).

    Centralizes LLM access for all internal callers; keep using this rather
    than importing the ``assistx.llm_client`` compatibility wrapper.
    """
    global _FACADE
    if _FACADE is None:
        _FACADE = LLMClient(model=model, backend=backend)
    return _FACADE


__all__ = ["LLMClient", "get_llm_client", "chat", "embed", "tool_json", "stream_chat"]
