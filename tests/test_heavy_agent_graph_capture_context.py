from dataclasses import replace
import json
import pytest
from assistx.heavy_agent_context import Assignment,pack
from assistx.heavy_agent_task_contract import Contract,Requirement
from assistx.heavy_agent_graph_context import ProjectionBinding,bind_projection,pack_projection
from assistx.heavy_agent_supervisor import PlanRejected
from assistx.lfm3_sensorgraph_evidence import TraceEvidence
from assistx.lfm3_sensorgraph_neighbors import NeighborEvidence
from test_lfm3_sensorgraph_evidence import fixture as trace_fixture
from test_lfm3_sensorgraph_neighbors import fixture as neighbor_fixture

def fixture(kind="trace"):
    g,pages=trace_fixture() if kind=="trace" else neighbor_fixture()
    # Capture timestamp is older than the retrieval clock.
    c=Contract("Analyze this recorded projection, not live state.",
        (Requirement("projection","read",g.source_id,"sensorgraph_pinned_projection",g.fingerprint),))
    a=Assignment("specialist","research",("projection",),(),256)
    b=ProjectionBinding(c.fingerprint,a.task_id,"projection",g.fingerprint,900)
    def read(source,**kw):return pages[[p.cursor for p in g.pages].index(kw["cursor"])]
    if kind=="trace":result=TraceEvidence(authorize=lambda *_:True,read_slice=read,clock=lambda:1500).retrieve("p",g)
    else:result=NeighborEvidence(authorize=lambda *_:True,read_neighbors=read,clock=lambda:1500).retrieve("p",g)
    return g,c,a,b,result

def bind(g,c,a,b,r,**kw):
    return bind_projection(c,a,"p",g,b,authorize=kw.get("authorize",lambda *_:True),
        retrieve=lambda *_:r,clock=kw.get("clock",lambda:1500))

@pytest.mark.parametrize("kind",["trace","neighbor"])
def test_all_pinned_pages_mandatory_and_capture_not_refreshed(kind):
    g,c,a,b,r=fixture(kind)
    bound=bind(g,c,a,b,r)
    assert len(bound.evidence)==4
    assert all(e.observed_at_ms==900 and e.evidence_kind=="recorded_graph_projection" for e in bound.evidence)
    packed=pack_projection(c,bound,(),lambda w:len(w.prompt.encode()),context_limit=100000,principal="p",authorize=lambda *_:True,clock=lambda:1500)
    assert set(packed.included)==set(bound.assignment.required_evidence_ids)
    payload=json.loads(packed.work.prompt.split("\n",1)[1])
    manifest=json.loads(next(e["content"] for e in payload["evidence_data"] if e["evidence_id"].endswith("-manifest")))
    assert manifest["freshness_verified"] is False and manifest["record_count"]==101
    assert len(manifest["pages"])==3
    with pytest.raises(PlanRejected):
        pack_projection(c,bound,(),lambda w:len(w.prompt.encode()),context_limit=2000,principal="p",authorize=lambda *_:True,clock=lambda:1500)
    with pytest.raises(PlanRejected):
        pack(c,replace(bound.assignment,required_evidence_ids=()),bound.evidence,
             lambda w:len(w.prompt.encode()),context_limit=100000,now_ms=1500)

def test_reject_wrong_requirement_or_stale_capture():
    g,c,a,b,r=fixture()
    changed=replace(c,requirements=(replace(c.requirements[0],check_id="live_health"),))
    with pytest.raises(PlanRejected):bind(g,changed,a,replace(b,contract_sha256=changed.fingerprint),r)
    with pytest.raises(PlanRejected):bind(g,c,a,replace(b,captured_at_ms=1100),r)
    # Explicitly short contract age: source cannot become fresh by reread.
    c=replace(c,max_age_ms=1000);b=replace(b,contract_sha256=c.fingerprint,captured_at_ms=1)
    with pytest.raises(PlanRejected):bind(g,c,a,b,r)

@pytest.mark.parametrize("bad",["missing","modified","overclaim","wrong_count","wrong_receipt"])
def test_reverify_not_just_trust_receipt_label(bad):
    g,c,a,b,r=fixture()
    if bad=="missing":r["partitions"].pop()
    if bad=="modified":r["partitions"][1]["projection"]["results"][0]["message"]="changed"
    if bad=="overclaim":r["freshness_verified"]=True
    if bad=="wrong_count":r["rows"]=100
    if bad=="wrong_receipt":r["receipt_sha256"]="0"*64
    with pytest.raises(PlanRejected):bind(g,c,a,b,r)

def test_recheck_authorization_before_publication():
    g,c,a,b,r=fixture();flags=iter((True,True,False))
    with pytest.raises(PlanRejected):bind(g,c,a,b,r,authorize=lambda *_:next(flags))

def test_planning_rechecks_authorization_after_tokenization():
    g,c,a,b,r=fixture()
    bound=bind(g,c,a,b,r)
    flags=iter((True,False))
    with pytest.raises(PlanRejected):
        pack_projection(c,bound,(),lambda w:len(w.prompt.encode()),context_limit=100000,
                        principal="p",authorize=lambda *_:next(flags),clock=lambda:1500)
