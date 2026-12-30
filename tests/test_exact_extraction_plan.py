import hashlib
import json
import pytest
from assistx.exact_extraction_plan import plan_exact_extraction as plan

def job(source='require(ok, "target")', question=None, expected="target"):
    j = dict(source_file="fixture.py", source_revision="a"*40, source=source,
             source_sha256=hashlib.sha256(source.encode()).hexdigest(),
             question=question or "In terminal, copy the exact second argument string of the single require call shown.",
             expected=expected)
    j["id"] = hashlib.sha256(json.dumps(j,sort_keys=True).encode()).hexdigest()
    return j

def row(j, state="queued"):
    return dict(id=j["id"], payload=j.copy(), state=state, has_receipt=state!="queued")

def test_separate_provenance_and_oracle_independence():
    a=job(expected="intentionally wrong")
    b=job(question="Interpret the source")
    c=job(source='require(ok, "old")')
    result=plan([a,b,c],[row(a),row(b),row(c,"rejected")])
    assert [d["route"] for d in result["decisions"]]==["deterministic_candidate","model_review"]
    assert result["decisions"][0]["value"]=="target"
    assert not result["production_claim"] and not result["inference_performed"]
    assert not result["queue_modified"] and not result["production_admission"]
    assert all("usage" not in d and "response_id" not in d for d in result["decisions"])

@pytest.mark.parametrize("state",["running","uncertain"])
def test_unresolved_effect_holds_all_new_work(state):
    a,b=job(),job(source='require(ok,"other")')
    r=plan([a,b],[row(a,state),row(b)])
    assert r["hold"] and r["decisions"][0]["route"]=="hold"
    assert "value" not in r["decisions"][0]

@pytest.mark.parametrize("mutation",["digest","id","payload","receipt","state","duplicate","missing"])
def test_rejects_bad_snapshot(mutation):
    a,b=job(),job(source='require(ok,"other")')
    manifest=[a,b]; rows=[row(a),row(b)]
    if mutation=="digest": a["source_sha256"]="0"*64
    if mutation=="id": a["id"]="0"*64
    if mutation=="payload": rows[0]["payload"]["source"]="other"
    if mutation=="receipt": rows[0]["has_receipt"]=True
    if mutation=="state": rows[0]["state"]="unknown"
    if mutation=="duplicate": rows[1]=rows[0]
    if mutation=="missing": rows.pop()
    with pytest.raises(ValueError): plan(manifest,rows)

def test_terminal_not_replayed():
    a=job()
    assert plan([a],[row(a,"accepted")])["decisions"]==[]
