import pytest
from assistx.core_endpoint_harnesses import CORE_HARNESSES, match_core_harness, resolve_projected_endpoint, plan_core_endpoint
from assistx.model_specific_agent_loop import PROFILES, Binding
from assistx.model_specific_claim_runner import ClaimedModel, run_claimed_model_loop
from test_model_specific_claim_runner import fixture
import json
import time
from types import SimpleNamespace

def projected(*aliases):
    providers=[]
    for alias in aliases:
        h=CORE_HARNESSES[alias]
        providers.append({"node_id":h.node_id,"runtime_instance_id":"runtime-"+h.resource_group,
                          "parallel_slots":1,"enabled":True,"models":[{"alias":alias,"provider_model":h.provider_model,
                          "model_instance_id":"physical-handle","artifact_fingerprint":"sha256:"+"a"*64,
                          "context_window":h.context_ceiling,"capabilities":["chat","local_only"]}]})
    return SimpleNamespace(generation=7,expires_at_ms=int(time.time()*1000)+60000,providers=providers)

@pytest.mark.parametrize("alias", CORE_HARNESSES)
def test_each_endpoint_is_bound_and_budgeted(monkeypatch, alias):
    h=CORE_HARNESSES[alias]
    assert h.input_ceiling+h.output_ceiling <= h.context_ceiling
    assert h.output_ceiling <= PROFILES[h.profile].output_tokens
    assert h.rounds <= PROFILES[h.profile].rounds
    args,claims,active,events,calls,tools=fixture(monkeypatch)
    args["model"]=ClaimedModel(Binding("physical-handle", h.profile),alias,h.provider_model,99999)
    args["projection"]=projected(alias)
    claims["allowed_model_aliases"]=[alias]
    claims["max_output_tokens"]=h.output_ceiling
    claims["max_input_tokens"]=99999
    payloads=[]
    def broker(token,model,payload,timeout,cid,index):
        payloads.append(payload)
        assert 0 < timeout <= h.wall_seconds
        return {"model":h.provider_model,"choices":[{"finish_reason":"stop","message":{"role":"assistant","content":json.dumps({"answer":"verified result"})}}]}
    args["broker"]=broker
    result=run_claimed_model_loop(**args)
    assert result.status=="completed"
    assert payloads[0]["model"]==h.provider_model
    assert payloads[0]["max_tokens"]==h.output_ceiling
    assert len(payloads)==1
    assert events[-1]["stage"]=="completed"

@pytest.mark.parametrize("alias", CORE_HARNESSES)
def test_wrong_model_rejected_before_journal(monkeypatch, alias):
    h=CORE_HARNESSES[alias]
    args,claims,active,events,calls,tools=fixture(monkeypatch)
    args["model"]=ClaimedModel(Binding("physical-handle", h.profile),alias,"wrong-provider",4096)
    args["projection"]=projected(alias)
    claims["allowed_model_aliases"]=[alias]
    with pytest.raises(ValueError,match="binding mismatch"):
        run_claimed_model_loop(**args)
    assert not events and not calls

def test_shared_host_resource_group_and_distinct_omni_profiles():
    assert CORE_HARNESSES["local/inkling-2-mini"].resource_group==CORE_HARNESSES["local/qwen4-35b-a3b"].resource_group
    assert CORE_HARNESSES["local/deathstar-lfm3-omni-2b-q8"].profile != CORE_HARNESSES["local/macbook-air-lfm3-omni-2b"].profile
    with pytest.raises(ValueError,match="exact core alias"):
        match_core_harness("generic","lfm3-omni-2b","omni_text")

def test_macbook_context_ceiling_fails_before_broker(monkeypatch):
    h=CORE_HARNESSES["local/macbook-air-lfm3-omni-2b"]
    args,claims,active,events,calls,tools=fixture(monkeypatch)
    args["model"]=ClaimedModel(Binding("physical-handle",h.profile),"local/macbook-air-lfm3-omni-2b",h.provider_model,99999)
    args["projection"]=projected(args["model"].router_alias)
    claims["allowed_model_aliases"]=[args["model"].router_alias]
    args["count_tokens"]=lambda *_:2049
    assert run_claimed_model_loop(**args).status=="unconfirmed"
    assert not calls


def test_projection_wrong_node_model_instance_and_ambiguity(monkeypatch):
    alias="local/inkling-2-mini"
    h=CORE_HARNESSES[alias]
    p=projected(alias)
    p.providers[0]["node_id"]="wrong-node"
    with pytest.raises(ValueError,match="identity"):
        resolve_projected_endpoint(p,alias)
    p=projected(alias)
    p.providers.append({**p.providers[0],"runtime_instance_id":"another-runtime"})
    with pytest.raises(ValueError,match="ambiguous"):
        resolve_projected_endpoint(p,alias)
    args,claims,active,events,calls,tools=fixture(monkeypatch)
    args["projection"]=projected(alias)
    args["model"]=ClaimedModel(Binding("substituted-handle",h.profile),alias,h.provider_model,4096)
    claims["allowed_model_aliases"]=[alias]
    with pytest.raises(ValueError,match="instance mismatch"):
        run_claimed_model_loop(**args)
    assert not calls and not events

def test_projected_context_lower_than_policy_is_enforced(monkeypatch):
    alias="local/macbook-air-lfm3-omni-2b"; h=CORE_HARNESSES[alias]
    args,claims,active,events,calls,tools=fixture(monkeypatch)
    p=projected(alias)
    p.providers[0]["models"][0]["context_window"]=512
    args["projection"]=p
    args["model"]=ClaimedModel(Binding("physical-handle",h.profile),alias,h.provider_model,4096)
    claims["allowed_model_aliases"]=[alias]
    args["count_tokens"]=lambda *_:129
    assert run_claimed_model_loop(**args).status=="unconfirmed"
    assert not calls

def test_planner_uses_all_core_roles_without_unapproved_fallback():
    p=projected(*CORE_HARNESSES)
    allowed=tuple(CORE_HARNESSES)
    for family,alias in (("engineering","local/inkling-2-mini"),("reasoning","local/qwen4-35b-a3b"),
                         ("specialist","local/xwing-inkling-2-mini"),("classification","local/macbook-air-lfm3-omni-2b"),
                         ("interactive","local/deathstar-lfm3-omni-2b-q8")):
        assert plan_core_endpoint(p,task_family=family,allowed_aliases=allowed).alias==alias
    assert plan_core_endpoint(p,task_family="engineering",allowed_aliases=allowed,
                             busy_groups=["x1-370-shared"]).alias=="local/xwing-inkling-2-mini"
    assert plan_core_endpoint(p,task_family="reasoning",allowed_aliases=allowed,
                             busy_groups=["x1-370-shared"],requested_alias="local/qwen4-35b-a3b") is None
    assert plan_core_endpoint(p,task_family="classification",allowed_aliases=["local/qwen4-35b-a3b"]) is None
    assert plan_core_endpoint(p,task_family="classification",allowed_aliases=allowed,
                             dispatch_counts={"local/macbook-air-lfm3-omni-2b":3}).alias=="local/deathstar-lfm3-omni-2b-q8"
    p.expires_at_ms=1
    assert plan_core_endpoint(p,task_family="engineering",allowed_aliases=allowed) is None

@pytest.mark.parametrize("family,alias", [
    ("engineering","local/inkling-2-mini"),("reasoning","local/qwen4-35b-a3b"),
    ("specialist","local/xwing-inkling-2-mini"),("classification","local/macbook-air-lfm3-omni-2b"),
    ("interactive","local/deathstar-lfm3-omni-2b-q8")])
def test_scheduler_entry_point_resolves_exact_physical_target(monkeypatch,family,alias):
    from assistx.model_specific_claim_runner import run_core_claimed_task
    args,claims,active,events,calls,tools=fixture(monkeypatch)
    args.pop("model")
    args["projection"]=projected(*CORE_HARNESSES)
    claims["allowed_model_aliases"]=list(CORE_HARNESSES)
    def broker(token,model,payload,timeout,cid,index):
        calls.append(model)
        assert model.router_alias==alias
        assert model.projected_endpoint.runtime_id=="runtime-"+CORE_HARNESSES[alias].resource_group
        assert model.projected_endpoint.artifact_fingerprint=="sha256:"+"a"*64
        return {"model":model.provider_model,"choices":[{"finish_reason":"stop","message":{"role":"assistant","content":'{"answer":"ok"}'}}]}
    args["broker"]=broker
    assert run_core_claimed_task(task_family=family,**args).status=="completed"
    assert len(calls)==1
    assert events[-1]["stage"]=="completed"

def test_scheduler_entry_point_denies_wrong_claim_or_unscoped_target(monkeypatch):
    from assistx.model_specific_claim_runner import run_core_claimed_task
    args,claims,active,events,calls,tools=fixture(monkeypatch)
    args.pop("model")
    args["projection"]=projected(*CORE_HARNESSES)
    claims["allowed_model_aliases"]=["local/inkling-2-mini"]
    assert run_core_claimed_task(task_family="reasoning",requested_alias="local/qwen4-35b-a3b",**args).status=="denied"
    claims["claim_id"]="wrong-claim"
    assert run_core_claimed_task(task_family="engineering",**args).status=="denied"
    assert not calls and not events


def test_two_inkling_models_require_distinct_node_and_runtime():
    a="local/inkling-2-mini";b="local/xwing-inkling-2-mini"
    p=projected(a,b)
    left,right=(resolve_projected_endpoint(p,x) for x in (a,b))
    assert left.policy.provider_model==right.policy.provider_model
    assert left.runtime_id!=right.runtime_id
    assert left.policy.resource_group!=right.policy.resource_group
    p.providers[1]["node_id"]="x1-370"
    with pytest.raises(ValueError,match="identity"):
        resolve_projected_endpoint(p,b)
    with pytest.raises(ValueError,match="retired core alias"):
        match_core_harness("local/ornith-1.5-35b","ornith-1.5-35b-a3b-apex-mtp","ornith")
