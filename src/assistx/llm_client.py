"""Backward-compatible wrapper for the relocated LLM client (W-23).

The canonical client lives in :mod:`assistx.llm` (implementation in
``assistx.llm.client``). This module re-exports it so existing
``from .llm_client import ...`` imports keep working. New code should call
``from .llm import get_llm_client`` and use the returned client instead.
"""

from .llm import (  # noqa: F401 — backward-compatible re-exports
    EMBED_MODEL,
    LLM_BACKEND,
    LLM_MODEL,
    OLLAMA_HOST,
    OPENAI_API_KEY,
    OPENAI_BASE_URL,
    LLMClient,
    chat,
    embed,
    get_llm_client,
    stream_chat,
    tool_json,
)
