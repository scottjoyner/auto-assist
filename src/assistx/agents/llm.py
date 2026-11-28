from typing import Any, Dict, List, Optional

from .. import llm


def chat(
    messages: List[Dict[str, str]],
    model: Optional[str] = None,
    json_mode: bool = False,
) -> str:
    return llm.get_llm_client().chat(messages, model=model, json_mode=json_mode)


def tool_json(messages: List[Dict[str, str]]) -> Dict[str, Any]:
    return llm.get_llm_client().tool_json(messages)
