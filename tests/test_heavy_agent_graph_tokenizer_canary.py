import importlib.util
from pathlib import Path
import pytest

spec=importlib.util.spec_from_file_location("graph_tokenizer",Path(__file__).parents[1]/"scripts/heavy_agent_graph_tokenizer_canary.py")
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)

def transport(path,body=None):
    if path=="/v1/models":return {"data":[{"id":m.MODEL}]}
    if path=="/props":return {"model_alias":m.MODEL,"total_slots":1,"is_sleeping":False,
                                "endpoint_slots":True,"chat_template":"fixture"}
    if path=="/slots":return [{"id":0,"is_processing":False,"n_ctx":4096}]
    if path=="/apply-template":return {"prompt":body["messages"][0]["content"]}
    if path=="/tokenize":return {"tokens":[1]*(len(body["content"])//4)}
    pytest.fail("unexpected inference call")

def test_native_sizing_only_and_fit_bound():
    result=m.run(transport)
    assert result["completion_attempts"]==0 and not result["admission_granted"]
    assert len(result["rows"])==6
    plan=result["partition_plan"]
    assert plan["records"]==50 and sum(f["end"]-f["start"] for f in plan["fragments"])==50
    assert all(f["prompt_tokens"]+f["output_tokens"]+1024<=4096 for f in plan["fragments"])
    dense=result["dense_partition_plan"]
    assert dense["records"]==50 and len(dense["fragments"])>1
    assert sum(f["end"]-f["start"] for f in dense["fragments"])==50
    assert all(f["prompt_tokens"]+f["output_tokens"]+1024<=4096 for f in dense["fragments"])
    assert any(r["fits"] for r in result["rows"]) and any(not r["fits"] for r in result["rows"])
    assert all(r["fits"]==(r["prompt_tokens"]+1280<=4096) for r in result["rows"])

def test_busy_runtime_rejects_without_tokenization():
    def busy(path,body=None):
        if path=="/slots":return [{"id":0,"is_processing":True,"n_ctx":4096}]
        assert path not in ("/tokenize","/apply-template")
        return transport(path,body)
    with pytest.raises(ValueError):m.run(busy)
