import json
from assistx.heavy_agent_inventory import Lane,observe,assess

L=Lane("node",1234,"http://127.0.0.1:1234")
def native(l,p):
    d={"/v1/models":{"data":[{"id":"/private/model.gguf"}]},
       "/slots":[{"id":0,"n_ctx":8192,"is_processing":False}]}
    return json.dumps(d[p]).encode()
def lm(l,p):
    d={"/v1/models":{"data":[{"id":"loaded"},{"id":"downloaded"},{"id":"embedding"}]},
       "/api/v1/models":{"models":[{"key":"loaded","type":"llm","loaded_instances":[{"id":"loaded","config":{"context_length":32768,"parallel":16}}]},
       {"key":"downloaded","type":"llm","loaded_instances":[]},
       {"key":"embedding","type":"embedding","loaded_instances":[{"id":"embedding","config":{}}]}]}}
    return json.dumps(d[p]).encode()
def test_native_observation_never_grants_slots():
    r=observe(L,native)
    assert r["idle_slots"]==1 and r["models"][0]["model"]=="model.gguf"
    assert "/private" not in repr(r)
    report=assess([r],{"node":1},{"node":True})
    assert report["nodes"][0]["dispatchable_slots"]==0
def test_loaded_not_catalog_and_not_physical_parallelism():
    r=observe(L,lm)
    assert len(r["models"])==1 and r["embedding_instances"]==1
    assert r["idle_slots"] is None and r["models"][0]["configured_parallel"]==16
def test_node_limit_not_slot_count():
    r=observe(L,native)
    s={**r,"port":1236}
    out=assess([r,s],{"node":1},{"node":True})
    assert out["nodes"][0]["status"]=="over_policy_observed"
def test_missing_not_zero_and_nas_policy():
    out=assess([],{"node":1,"nas":0},{"node":False,"nas":True})
    assert out["nodes"][0]["observed_generative_instances"] is None
    assert out["nodes"][0]["status"]=="offline"
    assert out["nodes"][1]["status"]=="nas_only"
def test_catalog_only_not_loaded():
    r=observe(L,lambda l,p:lm(l,p) if p=="/v1/models" else b'{}')
    assert r["status"]=="catalog_only" and r["models"]==[]
