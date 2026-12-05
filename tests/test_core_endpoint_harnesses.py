import pytest
from assistx.core_endpoint_harnesses import CORE_HARNESSES, match_core_harness
from assistx.model_specific_agent_loop import PROFILES, Binding
from assistx.model_specific_claim_runner import ClaimedModel, run_claimed_model_loop
from test_model_specific_claim_runner import fixture
import json

@pytest.mark.parametrize("alias", CORE_HARNESSES)
def test_each_endpoint_is_bound_and_budgeted(monkeypatch, alias):
    h=CORE_HARNESSES[alias]
    assert h.input_ceiling+h.output_ceiling <= h.context_ceiling
    assert h.output_ceiling <= PROFILES[h.profile].output_tokens
    assert h.rounds <= PROFILES[h.profile].rounds
    args,claims,active,events,calls,tools=fixture(monkeypatch)
    args["model"]=ClaimedModel(Binding("physical-handle", h.profile),alias,h.provider_model,99999)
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
    claims["allowed_model_aliases"]=[args["model"].router_alias]
    args["count_tokens"]=lambda *_:2049
    assert run_claimed_model_loop(**args).status=="unconfirmed"
    assert not calls
