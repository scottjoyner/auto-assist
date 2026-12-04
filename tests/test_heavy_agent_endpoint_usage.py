import json
from copy import deepcopy
import pytest
from assistx.heavy_agent_endpoint_usage import Endpoint,observe,parse_counters,delta,UsageUnavailable

E=Endpoint("node","lane","http://127.0.0.1:8100","model",True)
def fetch(e,path):
    if path=="/v1/models":return json.dumps({"data":[{"id":"model"}]}).encode()
    if path=="/slots":return b'[{"id":0,"n_ctx":4096,"is_processing":false}]'
    return b'# TYPE llamacpp:prompt_tokens_total counter\nllamacpp:prompt_tokens_total 123\nllamacpp:tokens_predicted_total 45\n'
def test_readonly_alias_and_idle_not_continuity():
    r=observe(E,fetch)
    assert r["identity"]=="matched_alias" and r["slots"]["processing"]==0
    assert r["counter_status"]=="observed_unpinned"
    with pytest.raises(UsageUnavailable):delta(r,r)
def test_counter_delta_requires_epoch_and_monotonic_values():
    a=observe(E,fetch,continuity=lambda _:"a"*64)
    b=deepcopy(a);b["observed_at_ms"]+=1000;b["counters"]["prompt_tokens"]+=10
    assert delta(a,b)["prompt_tokens"]==10
    b["counters"]["generated_tokens"]=0
    with pytest.raises(UsageUnavailable):delta(a,b)
def test_missing_metrics_does_not_create_zero_count():
    def f(e,p):
        if p=="/metrics":raise OSError("disabled")
        return fetch(e,p)
    r=observe(E,f)
    assert r["counters"] is None and r["slots"]["processing"]==0
def test_epoch_drift():
    epochs=iter(("a"*64,"b"*64))
    r=observe(E,fetch,continuity=lambda _:next(epochs))
    assert r["continuity_epoch"] is None
@pytest.mark.parametrize("raw",[b'{}',b'llamacpp:prompt_tokens_total 1\nllamacpp:prompt_tokens_total 2\nllamacpp:tokens_predicted_total 1',b'llamacpp:prompt_tokens_total -1\nllamacpp:tokens_predicted_total 1'])
def test_invalid_metrics(raw):
    with pytest.raises(UsageUnavailable):parse_counters(raw)
