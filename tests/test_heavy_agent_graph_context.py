from copy import deepcopy
from dataclasses import replace
import json
import pytest
from assistx.heavy_agent_context import Assignment
from assistx.heavy_agent_task_contract import Contract,Requirement
from assistx.heavy_agent_graph_context import GraphBinding,prepare_graph_context
from assistx.heavy_agent_supervisor import PlanRejected
from assistx.lfm3_sensorgraph_evidence import TraceEvidence
from assistx.lfm3_sensorgraph_neighbors import NeighborEvidence
from test_lfm3_sensorgraph_evidence import fixture as trace_fixture
from test_lfm3_sensorgraph_neighbors import fixture as edge_fixture

def setup(kind="trace"):
    g,p=(trace_fixture() if kind=="trace" else edge_fixture())
    pages=iter(p)
    reader=lambda *a,**kw:deepcopy(next(pages))
    service=(TraceEvidence(authorize=lambda *_:True,read_slice=reader,clock=lambda:1500)
        if kind=="trace" else NeighborEvidence(authorize=lambda *_:True,read_neighbors=reader,clock=lambda:1500))
    r=service.retrieve("p",g)
    c=Contract("Analyze only the recorded graph projection.",(
        Requirement("review","answer","graph","historical_graph_projection","analysis of historical evidence"),))
    a=Assignment("worker","research",("review",),(),256)
    b=GraphBinding(c.fingerprint,a.task_id,a.requirement_ids,g,1500)
    return c,a,b,r

def run(c,a,b,r,*,auth=lambda *_:True,limit=200000,count=lambda w:len(w.prompt.encode())):
    return prepare_graph_context("p",c,a,b,r,auth,count,context_limit=limit,clock=lambda:1500)

@pytest.mark.parametrize("kind",["trace","edge"])
def test_all_verified_pages_mandatory_and_caveats_preserved(kind):
    c,a,b,r=setup(kind)
    assigned,e,p=run(c,a,b,r)
    assert len(e)==3 and len(p.included)==3 and not p.omitted
    assert set(assigned.required_evidence_ids)==set(p.included)
    assert len({x.receipt_id for x in e})==3
    for i,block in enumerate(e):
        body=json.loads(block.content)
        assert body["projection"]==r["partitions"][i]["projection"]
        assert body["limitations"]["freshness_verified"] is False
        assert body["limitations"]["historical_projection_only"] is True

def test_no_silent_loss_or_scope_drift():
    c,a,b,r=setup()
    with pytest.raises(PlanRejected):run(c,a,b,r,limit=1024)
    with pytest.raises(PlanRejected):run(c,replace(a,required_evidence_ids=("external",)),b,r)
    with pytest.raises(PlanRejected):run(c,a,replace(b,task_id="other"),r)
    with pytest.raises(PlanRejected):run(c,a,b,{**r,"partitions":r["partitions"][:-1]})
    tampered=deepcopy(r);tampered["partitions"][1]["projection"]["results"][0]["message"]="changed"
    with pytest.raises(PlanRejected):run(c,a,b,tampered)
    with pytest.raises(PlanRejected):run(c,a,b,{**r,"freshness_verified":True})

def test_auth_checked_before_tokenization_and_after():
    c,a,b,r=setup()
    with pytest.raises(PlanRejected):
        run(c,a,b,r,auth=lambda *_:False,count=lambda _:pytest.fail("tokenized"))
    flags=iter((True,True,False))
    with pytest.raises(PlanRejected):run(c,a,b,r,auth=lambda *_:next(flags))

def test_live_requirements_cannot_be_satisfied_by_historical_pages():
    c,a,b,r=setup()
    c=replace(c,requirements=(replace(c.requirements[0],check_id="live_health"),))
    with pytest.raises(PlanRejected):run(c,a,replace(b,contract_sha256=c.fingerprint),r)
