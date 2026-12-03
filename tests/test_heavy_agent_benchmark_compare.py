from copy import deepcopy
import pytest
from assistx.heavy_agent_benchmark_compare import compare,ComparisonHold

def report(jobs=8,seconds=80):
    cases=[str(i) for i in range(jobs)]
    r={"model":"ornith","config_sha256":"a","suite_sha256":"b","case_sha256":cases,
       "jobs_requested":jobs,"jobs_attempted":jobs,"passes":jobs,"output_budget":512,
       "wall_seconds":seconds,"status":"verified_canary","config_unchanged":True,
       "admission_granted":False,"results":[{"case":i,"case_sha256":c,"isolated_pass":True,
           "completion_tokens":100,"reasoning_tokens":60} for i,c in enumerate(cases)]}
    return {"result":r,"status":"verified_canary","functional_pass":True,"resource_pass":True,
            "resource_policy":{"allow_background_swap_in":False},"admission_granted":False}
def test_comparable_only_matched_complete_runs():
    r=compare(report(),report(seconds=40))
    assert r["status"]=="comparable_canary" and r["throughput_ratio"]==2
    assert r["baseline"]["verified_reasoning_fraction"]==.6
    assert not r["admission_granted"]
def test_hold_or_small_sample_never_ranked():
    a=report();b=report();b["resource_pass"]=False
    assert compare(a,b)["throughput_ratio"] is None
    assert compare(report(2),report(2))["status"]=="hold"
def test_suite_or_policy_mismatch():
    a=report();b=report();b["result"]["suite_sha256"]="different"
    with pytest.raises(ComparisonHold):compare(a,b)
    b=report();b["resource_policy"]["allow_background_swap_in"]=True
    with pytest.raises(ComparisonHold):compare(a,b)
def test_wrong_case_or_usage_rejected():
    a=report();b=report();b["result"]["results"][0]["case_sha256"]="wrong"
    with pytest.raises(ComparisonHold):compare(a,b)
    b=report();b["result"]["results"][0]["reasoning_tokens"]=100
    with pytest.raises(ComparisonHold):compare(a,b)
