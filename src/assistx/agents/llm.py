from .. import llm


def chat(
    messages: list[dict[str, str]],
    model: str | None = None,
    json_mode: bool = False,
) -> str:
    return llm.get_llm_client().chat(messages, model=model, json_mode=json_mode)


def tool_json(messages: list[dict[str, str]], model: str | None = None) -> dict[str, object]:
    return llm.get_llm_client().tool_json(messages, model=model)
