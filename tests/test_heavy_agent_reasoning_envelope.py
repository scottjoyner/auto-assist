import pytest
from assistx.heavy_agent_reasoning_envelope import normalize,EnvelopeHold

def response():
    return {"model":"ornith","choices":[{"finish_reason":"stop","message":{
        "role":"assistant","content":"result","reasoning_content":"private reasoning"}}],
        "usage":{"prompt_tokens":8521,"completion_tokens":219,"total_tokens":8740,
                 "completion_tokens_details":{"reasoning_tokens":172}}}
def check(r,mode="isolated",**kw):
    return normalize(r,model="ornith",mode=mode,context_limit=262144,output_budget=512,**kw)
def test_isolated_preserves_only_final_and_usage():
    f=check(response())
    assert f.answer=="result" and f.reasoning_tokens==172 and f.completion_tokens==219
    assert "private" not in repr(f)
def test_strict_remains_strict():
    r=response()
    with pytest.raises(EnvelopeHold):check(r,"strict")
    r["choices"][0]["message"].pop("reasoning_content")
    r["usage"]["completion_tokens_details"]["reasoning_tokens"]=0
    assert check(r,"strict").reasoning_tokens==0
@pytest.mark.parametrize("reason",[0,219,220,-1,True,"172"])
def test_inconsistent_reasoning_usage(reason):
    r=response();r["usage"]["completion_tokens_details"]["reasoning_tokens"]=reason
    with pytest.raises(EnvelopeHold):check(r)
@pytest.mark.parametrize("change",[
    {"content":"<think>hidden</think> result"},{"content":"<|channel|>analysis"},
    {"content":""},{"reasoning_content":None},{"reasoning_content":{}},
    {"reasoning":"other channel"},{"tool_calls":[{"id":"x"}]},
    {"role":"user"},{"refusal":"no"}])
def test_unsupported_channels(change):
    r=response();r["choices"][0]["message"].update(change)
    with pytest.raises(EnvelopeHold):check(r)
def test_exact_prompt_and_terminal_required():
    with pytest.raises(EnvelopeHold):check(response(),expected_prompt_tokens=8520)
    r=response();r["choices"][0]["finish_reason"]="length"
    with pytest.raises(EnvelopeHold):check(r)
def test_total_tokens():
    r=response();r["usage"]["total_tokens"]=8568
    with pytest.raises(EnvelopeHold):check(r)
