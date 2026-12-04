import pytest
from assistx.heavy_agent_benchmark import task,grade,run

def response(content='{"total":689,"record_ids":[0,1,2]}', tokens=100):
    return {"model":"test","choices":[{"finish_reason":"stop","message":{"content":content}}],
            "usage":{"prompt_tokens":tokens,"completion_tokens":20}}
def check(value):
    return grade(value,task(0,3).expected,model="test",min_prompt_tokens=50,
                 context_limit=1024,output_budget=128)
def test_correct():
    assert check(response())==(True,"correct")
@pytest.mark.parametrize("content",['{"total":688,"record_ids":[0,1,2]}',
    '{"total":689,"total":689,"record_ids":[0,1,2]}',
    '{"total":689,"record_ids":[false,1,2]}'])
def test_bad(content):
    assert not check(response(content))[0]
def test_token_budget():
    assert not check(response(tokens=20))[0]
    assert not check(response(tokens=1000))[0]
def test_failed_transport_not_counted():
    def complete(*args): raise TimeoutError()
    result=run(complete,model="test",records=3,jobs=2,concurrency=2,context_limit=1024,min_prompt_tokens=50)
    assert result["passes"]==0 and result["admission"] is False
def test_parallel_identity():
    with pytest.raises(ValueError):
        run(None,model="test",records=3,jobs=2,concurrency=5,context_limit=1024,min_prompt_tokens=50)


def test_extraction_evidence_and_transport_separated():
    from assistx.heavy_agent_benchmark import extraction_task, grade_extraction
    t = extraction_task(0, 120)
    import json
    r = response(json.dumps(t.expected),tokens=2084)
    def g():
        return grade_extraction(r,t.expected,model="test",min_prompt_tokens=1000,
                                context_limit=4096,output_budget=192)
    assert g()["strict_pass"] and g()["verified_total"] == 689
    r["choices"][0]["message"]["reasoning_content"] = "internal"
    assert g()["evidence_correct"] and not g()["strict_pass"]
    assert g()["verified_total"] is None
    del r["choices"][0]["message"]["reasoning_content"]
    r["usage"]["completion_tokens_details"] = {"reasoning_tokens":119}
    assert g()["reasoning_present"] and not g()["strict_pass"]
    del r["usage"]["completion_tokens_details"]
    r["choices"][0]["finish_reason"] = "length"
    assert g()["evidence_correct"] and not g()["strict_pass"]


def test_extraction_rejects_bool_and_duplicate_keys():
    from assistx.heavy_agent_benchmark import extraction_task,grade_extraction
    t=extraction_task(0,3)
    for raw in ('{"records":[{"id":false,"units":113},{"id":1,"units":229},{"id":2,"units":347}]}',
                '{"records":[],"records":[]}'):
        r=grade_extraction(response(raw),t.expected,model="test",min_prompt_tokens=50,
                           context_limit=1024,output_budget=128)
        assert not r["strict_pass"] and r["verified_total"] is None


class NativeServer:
    def __init__(self):
        self.calls=[]
        self.bad_slot=False
        self.busy=False
        self.tokens=100
    def __call__(self,path,body=None):
        import json
        from assistx.heavy_agent_benchmark import extraction_task
        self.calls.append((path,body))
        if path=="/v1/models":return {"data":[{"id":"test"}]}
        if path=="/props":return {"model_alias":"test","chat_template":"template","is_sleeping":False,
                                  "endpoint_slots":True,"total_slots":2}
        if path=="/slots":return [{"id":i,"n_ctx":4096,"is_processing":self.busy} for i in range(2)]
        if path=="/apply-template":
            prompt=body["messages"][0]["content"]
            index=next(i for i in range(16) if extraction_task(i,3).prompt==prompt)
            return {"prompt":str(index)}
        if path=="/tokenize":return {"tokens":[int(body["content"])]*self.tokens}
        if path=="/completion":
            slot=body["id_slot"]
            return {"id_slot":1-slot if self.bad_slot else slot,"model":"test","stop":True,
                    "stop_type":"eos","truncated":False,"tokens_evaluated":len(body["prompt"]),
                    "tokens_predicted":20,"content":json.dumps(extraction_task(body["prompt"][0],3).expected)}
        raise AssertionError(path)


def native(s,**kw):
    from assistx.heavy_agent_benchmark import run_native_extraction
    return run_native_extraction(s,model="test",records=3,jobs=4,concurrency=2,**kw)


def test_native_waves_verify_distinct_slots():
    r=native(NativeServer())
    assert r["passes"]==4 and r["terminal_idle_same_profile"] and not r["admission"]
    assert [row["slot_returned"] for row in r["results"]]==[0,1,0,1]
def test_native_wrong_slot_stops_later_waves():
    s=NativeServer();s.bad_slot=True
    r=native(s)
    assert r["passes"]==0 and r["jobs_attempted"]==2
    assert all(row["reason"]=="native_terminal_mismatch" for row in r["results"])
def test_native_busy_or_oversized_never_dispatches():
    for s in (NativeServer(),NativeServer()):
        if not s.calls and s.tokens==100:s.busy=True
        with pytest.raises(ValueError):native(s)
        assert not any(p=="/completion" for p,_ in s.calls)
    s=NativeServer();s.tokens=4000
    with pytest.raises(ValueError):native(s)
    assert not any(p=="/completion" for p,_ in s.calls)


def test_isolated_extraction_keeps_strict_and_specialist_results_distinct():
    import json
    from assistx.heavy_agent_benchmark import extraction_task,grade_isolated_extraction
    t=extraction_task(0,120)
    r=response(json.dumps(t.expected),tokens=2084)
    r["usage"]["completion_tokens_details"]={"reasoning_tokens":5}
    r["choices"][0]["message"]["reasoning_content"]="private"
    kwargs=dict(model="test",min_prompt_tokens=1000,context_limit=4096,output_budget=192)
    g=grade_isolated_extraction(r,t.expected,**kwargs)
    assert g["evidence_correct"] and not g["strict_pass"] and g["isolated_pass"]
    assert g["isolated_verified_total"]==689 and g["final_channel_tokens"]==15
    assert "private" not in repr(g)
    r["usage"]["completion_tokens_details"]["reasoning_tokens"]=0
    assert not grade_isolated_extraction(r,t.expected,**kwargs)["isolated_pass"]
