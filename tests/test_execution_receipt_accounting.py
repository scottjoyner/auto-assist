import copy
import pytest
from assistx.execution_receipt_accounting import reconcile_selected_executions as reconcile

ACCOUNT = "tailscale:" + "a"*24
CID = "agentloop:" + "b"*64
REQUEST = "kmr:" + "c"*32
MODEL = "model:v1:" + "d"*32
ROUTER = "12345678-1234-4234-8234-123456789abc"
BINDING = dict(node_id="fixture-node", runtime_instance_id="fixture-runtime",
               model_instance_id="fixture-instance", provider_model="fixture-model",
               artifact_fingerprint="fixture-artifact")


def usage(a=8, b=2):
    return dict(prompt_tokens=a, completion_tokens=b, total_tokens=a+b)


def mobile(*, request=REQUEST, counts=None, router=ROUTER):
    u = usage() if counts is None else counts
    a = dict(schema_version=1, source="router_observed_direct_completion",
             hardware_attested=False, mobile_request_id=request, requested_model_handle=MODEL,
             router_request_id=router, latency_ms=100, provider_id="fixture-provider", **BINDING)
    return ACCOUNT, request, dict(schema_version=1, source="assistx_mobile_inference_receipt",
        scope="account", account_id=ACCOUNT, request_id=request, requested_model_handle=MODEL,
        state="completed", events=[dict(event_type="mobile.inference.started",ts_ms=1),
                                   dict(event_type="mobile.inference.completed",ts_ms=2)],
        usage=u, usage_source="provider_reported", execution_attribution=a)


def specialist(*, cid=CID, counts=None, router=ROUTER):
    u = usage() if counts is None else counts
    a = dict(schema_version=1, source="trusted_broker_reported_completion", hardware_attested=False,
             correlation_id=cid, round=1, router_request_id=router, response_sha256="a"*64,
             **BINDING, usage=u, usage_source="provider_reported")
    loop = dict(profile="omni_text", round=1, model_handle=BINDING["model_instance_id"])
    return ACCOUNT, cid, dict(schema_version=1, source="assistx_trace_index",
        scope="fleet_operator", account_id=ACCOUNT, correlation_id=cid, truncated=False,
        events=[dict(event_type="agentloop.inference.started",ts_ms=1,agent_loop=loop),
                dict(event_type="agentloop.inference.received",ts_ms=2,
                     agent_loop={**loop, "usage":u, "usage_source":"provider_reported", "completion_evidence":a})])


def test_matching_sources_and_repeated_projection_count_once():
    m,s = mobile(),specialist()
    r = reconcile(mobile=[m,m],specialist=[s,s])
    assert r["completion_observations"] == 4
    assert r["unique_router_ids"] == r["counted_executions"] == 1
    assert r["duplicate_attributed_observations"] == 3
    assert r["total_tokens"] == 10
    assert r["groups"][0]["executions"] == 1
    assert ACCOUNT not in str(r) and CID not in str(r) and ROUTER not in str(r)


def test_cross_source_conflicting_usage_withholds_entire_execution():
    r = reconcile(mobile=[mobile()], specialist=[specialist(counts=usage(7,3))])
    assert r["conflicting_router_ids"] == 1 and r["counted_executions"] == 0
    assert r["total_tokens"] is None and not r["groups"]


def test_same_source_aliases_are_conflicts_even_when_usage_matches():
    r = reconcile(mobile=[mobile(),mobile(request="kmr:"+"e"*32)],
                  specialist=[specialist()])
    assert r["conflicting_router_ids"] == 1
    assert r["total_tokens"] is None


def test_distinct_router_ids_count_separately_and_zero_is_known():
    r = reconcile(mobile=[mobile(counts=usage(0,0))],
                  specialist=[specialist(router="22345678-1234-4234-8234-123456789abc")])
    assert r["counted_executions"] == 2 and r["total_tokens"] == 10
    assert reconcile(mobile=[mobile(counts=usage(0,0))])["total_tokens"] == 0


def test_missing_usage_and_unattributed_records_do_not_invent_counts():
    m = mobile()
    m[2].update(usage=None, usage_source=None)
    s = specialist()
    loop = s[2]["events"][1]["agent_loop"]
    del loop["usage"]; del loop["usage_source"]
    loop["completion_evidence"].update(usage=None,usage_source=None)
    r = reconcile(mobile=[m], specialist=[s])
    assert r["missing_usage_router_ids"] == 1 and r["total_tokens"] is None
    m[2]["execution_attribution"] = None
    assert reconcile(mobile=[m])["unattributed_observations"] == 1
    assert reconcile()["total_tokens"] is None


def test_wrong_scope_truncated_bad_usage_and_excessive_selection_fail_closed():
    m,s = mobile(),specialist()
    with pytest.raises(ValueError):
        reconcile(mobile=[("tailscale:"+"f"*24,REQUEST,m[2])])
    with pytest.raises(ValueError):
        reconcile(specialist=[(ACCOUNT,CID,{**s[2],"truncated":True})])
    bad = copy.deepcopy(m)
    bad[2]["usage"]["prompt_tokens"] = True
    with pytest.raises(ValueError):
        reconcile(mobile=[bad])
    with pytest.raises(ValueError):
        reconcile(mobile=[m]*65)
    with pytest.raises(ValueError):
        reconcile(specialist=[(ACCOUNT,CID,{**s[2],"events":s[2]["events"][1:]})])


def test_same_logical_completion_with_multiple_router_ids_is_withheld():
    m = mobile()
    other = mobile(router="22345678-1234-4234-8234-123456789abc")
    r = reconcile(mobile=[m, other])
    assert r["conflicting_router_ids"] == 2
    assert r["counted_executions"] == 0 and r["total_tokens"] is None
    s = specialist()
    other_s = specialist(router="22345678-1234-4234-8234-123456789abc")
    r = reconcile(specialist=[s, other_s])
    assert r["conflicting_router_ids"] == 2 and r["total_tokens"] is None


def test_unknown_specialist_event_kind_is_rejected():
    s = specialist()
    s[2]["events"].append({"ts_ms":3,"event_type":"agentloop.invented.event",
                            "agent_loop":{"round":1,"profile":"omni_text","model_handle":"fixture-instance"}})
    with pytest.raises(ValueError):
        reconcile(specialist=[s])
