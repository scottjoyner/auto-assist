"""Qualification of owner-only transport with synthetic HTTP and custody evidence."""
from dataclasses import replace
import copy
import json
import time
import httpx
import pytest
from assistx.bound_loop_lmstudio_transport import (
    OwnerLMStudioTransport, LMStudioTransportHold, inventory_snapshot)
from test_mobile_physical_execution import host, make_effect, terminal_for, TARGET

MODEL="fixture-model"
REQUEST=b'{"model":"fixture-model","stream":false,"messages":[{"role":"user","content":"test"}],"max_tokens":10}'
RESPONSE=b'{"model":"fixture-model","choices":[{"finish_reason":"stop","message":{"role":"assistant","content":"synthetic"}}]}'
ROSTER={"models":[{"key":MODEL,"type":"llm","max_context_length":1048576,
    "loaded_instances":[{"id":MODEL,"config":{"context_length":376064,"parallel":6}}]},
    {"key":"other","type":"llm","max_context_length":1048576,
    "loaded_instances":[{"id":"other","config":{"context_length":376064,"parallel":4}}]}]}


def test_inventory_binds_all_loaded_models():
    a=inventory_snapshot(ROSTER,MODEL)
    assert (a.configured_context,a.configured_parallel,a.loaded_instances)==(376064,6,2)
    assert inventory_snapshot({"models":list(reversed(ROSTER["models"]))},MODEL)==a
    b=copy.deepcopy(ROSTER);b["models"][1]["loaded_instances"][0]["config"]["parallel"]=1
    assert inventory_snapshot(b,MODEL)!=a
    for invalid in ({"error":"unsupported"}, {"models":[]},
                    {"models":[ROSTER["models"][0]]*2}):
        with pytest.raises(LMStudioTransportHold):inventory_snapshot(invalid,MODEL)


@pytest.mark.parametrize("mode",["success","resource_hold","custody_hold","inventory_error",
    "http_error","redirect","wrong_model","roster_drift","missing_native_evidence",
    "wrong_slot","wrong_digest","cancel_after_post","oversize","duplicate_keys"])
def test_owner_lmstudio_transport(host,mode):
    effect,_,_=make_effect(host)
    cancel=effect.begin_effect()
    calls=[]
    def serve(req):
        calls.append(req.method)
        assert req.url.host=="127.0.0.1"
        if req.method=="GET":
            data=copy.deepcopy(ROSTER)
            if mode=="inventory_error":data={"error":"unsupported"}
            if mode=="roster_drift" and calls.count("GET")==2:
                data["models"][1]["loaded_instances"][0]["config"]["parallel"]=1
            return httpx.Response(200,json=data)
        assert req.url.path=="/v1/chat/completions" and req.content==REQUEST
        if mode=="http_error":return httpx.Response(503,json={"error":"unavailable"})
        if mode=="redirect":return httpx.Response(302,headers={"location":"http://127.0.0.1:1234/elsewhere"})
        raw=RESPONSE
        if mode=="wrong_model":raw=raw.replace(b"fixture-model",b"other")
        if mode=="duplicate_keys":raw=raw.replace(b'{"model":',b'{"model":"other","model":')
        if mode=="oversize":raw=b"x"*(2*1024*1024+1)
        if mode=="cancel_after_post":cancel.set()
        return httpx.Response(200,content=raw,headers={"content-type":"application/json"})
    def attest(target,held,before,after,request_digest,raw):
        assert before==after and raw==RESPONSE and held is effect
        if mode=="missing_native_evidence":return None
        obs=terminal_for(effect,raw)
        if mode=="wrong_slot":obs=replace(obs,slot=1)
        if mode=="wrong_digest":obs=replace(obs,response_sha256="0"*64)
        return obs
    transport=OwnerLMStudioTransport(base_url="http://127.0.0.1:1234",provider_model=MODEL,
        resource_guard=lambda *_:mode!="resource_hold",
        pre_dispatch_attestation=lambda *_:mode!="custody_hold",
        terminal_attestation=attest,transport=httpx.MockTransport(serve))
    try:
        if mode=="success":
            result=transport(TARGET,REQUEST,effect,time.monotonic()+10,cancel)
            assert result.response_bytes==RESPONSE
            assert result.observation.slot==effect.binding.slot
            assert calls==["GET","POST","GET"]
        else:
            with pytest.raises(LMStudioTransportHold):
                transport(TARGET,REQUEST,effect,time.monotonic()+10,cancel)
            assert calls.count("POST")<=1
            if mode in ("resource_hold","custody_hold","inventory_error"):
                assert calls==["GET"]
    finally:
        effect.close()


@pytest.mark.parametrize("url",["http://example.com:1234","http://127.0.0.1:1234/path",
    "http://127.0.0.1:1234?x=1","http://user:pass@127.0.0.1:1234"])
def test_non_owner_local_endpoint_rejected(url):
    with pytest.raises(LMStudioTransportHold):
        OwnerLMStudioTransport(base_url=url,provider_model=MODEL,resource_guard=lambda *_:True,
            pre_dispatch_attestation=lambda *_:True,terminal_attestation=lambda *_:None)
