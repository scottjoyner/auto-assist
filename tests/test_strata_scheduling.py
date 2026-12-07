import pytest,time
from assistx.core_endpoint_harnesses import plan_core_endpoint,resolve_projected_endpoint
from test_core_endpoint_harnesses import projected
from test_model_specific_claim_runner import fixture
from assistx.model_specific_claim_runner import run_core_claimed_task
A="local/qwen4-35b-a3b-strata"
Q="local/qwen4-35b-a3b"
I="local/inkling-2-mini"
def test_explicit_selection():
    p=projected(A,Q);assert plan_core_endpoint(p,task_family="reasoning",allowed_aliases=[A,Q],requested_alias=A).alias==A
def test_existing_default():
    p=projected(A,Q);assert plan_core_endpoint(p,task_family="reasoning",allowed_aliases=[A,Q]).alias==Q
def test_only_allowed():
    p=projected(A,Q);assert plan_core_endpoint(p,task_family="reasoning",allowed_aliases=[A]).alias==A
def test_unapproved():
    p=projected(A,Q);assert plan_core_endpoint(p,task_family="reasoning",allowed_aliases=[Q],requested_alias=A) is None
def test_busy_shared_group():
    p=projected(A,I);assert plan_core_endpoint(p,task_family="reasoning",allowed_aliases=[A,I],busy_groups=["x1-370-shared"]) is None
def test_expired():
    p=projected(A);p.expires_at_ms=1;assert plan_core_endpoint(p,task_family="reasoning",allowed_aliases=[A]) is None
def test_wrong_family():
    with pytest.raises(ValueError):plan_core_endpoint(projected(A),task_family="classification",allowed_aliases=[A],requested_alias=A)
def test_wrong_provider():
    p=projected(A);p.providers[0]["models"][0]["provider_model"]="qwen/qwen4-35b-a3b";assert plan_core_endpoint(p,task_family="reasoning",allowed_aliases=[A]) is None
def test_claimed_task(monkeypatch):
    args,claims,active,events,calls,tools=fixture(monkeypatch);args.pop("model");args["projection"]=projected(A);claims["allowed_model_aliases"]=[A]
    def broker(token,model,payload,timeout,cid,index):
        calls.append(model);assert model.router_alias==A and payload["model"]=="qwen4-35b-a3b-balanced"
        return {"model":model.provider_model,"choices":[{"finish_reason":"stop","message":{"role":"assistant","content":"{\"answer\":\"ok\"}"}}]}
    args["broker"]=broker;assert run_core_claimed_task(task_family="reasoning",requested_alias=A,**args).status=="completed";assert len(calls)==1
