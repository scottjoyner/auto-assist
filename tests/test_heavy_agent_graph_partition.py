import json
from dataclasses import replace
import pytest
from assistx.heavy_agent_graph_partition import plan_partitions
from assistx.heavy_agent_graph_codec import decode_page
from assistx.heavy_agent_supervisor import PlanRejected
from assistx.lfm3_sensorgraph_evidence import canonical
from test_heavy_agent_graph_capture_context import fixture,bind

def plan(c,b,**kw):
    return plan_partitions(c,b,kw.pop("count_tokens",lambda w:len(w.prompt.encode())//4),
        principal="p",authorize=kw.pop("authorize",lambda *_:True),clock=lambda:1500,
        profile_id="fixture-profile",tokenizer_identity="a"*64,
        token_sequence_sha256=lambda w:__import__("hashlib").sha256(w.prompt.encode()).hexdigest(),
        context_limit=kw.pop("context_limit",3000),**kw)

@pytest.mark.parametrize("kind",["trace","neighbor"])
def test_partition_coverage_and_reconstruction(kind):
    g,c,a,b,r=fixture(kind);bound=bind(g,c,a,b,r)
    p=plan(c,bound)
    assert p.rows==101 and len(p.fragments)>=3
    for i,part in enumerate(r["partitions"]):
        rows=[];offset=0
        for f in (f for f in p.fragments if f.page_index==i):
            payload=json.loads(f.work.prompt.split("\n",1)[1])
            assert payload["partial_only"] and not payload["global_completion_permitted"]
            assert f.start==offset and f.end>=f.start
            assert f.prompt_tokens+f.work.output_tokens+1024<=3000
            body=json.loads(decode_page(payload["fragment"])) if f.encoding=="columnar" else payload["fragment"]
            rows.extend(body["projection"]["results"]);offset=f.end
        assert canonical(rows)==canonical(part["projection"]["results"])
        assert offset==part["rows"]

def test_split_and_bound_exhaustion():
    g,c,a,b,r=fixture();bound=bind(g,c,a,b,r)
    def count(w):
        p=json.loads(w.prompt.split("\n",1)[1])
        return 1500+100*(p["row_end_exclusive"]-p["row_start_inclusive"])
    p=plan(c,bound,count_tokens=count,context_limit=4096)
    assert len(p.fragments)>3
    with pytest.raises(PlanRejected):plan(c,bound,count_tokens=count,context_limit=4096,max_fragments=2)
    with pytest.raises(PlanRejected):plan(c,bound,count_tokens=lambda w:100000)

def test_reject_bad_parent_and_revocation():
    g,c,a,b,r=fixture();bound=bind(g,c,a,b,r)
    altered=replace(bound.evidence[1],content=bound.evidence[1].content.replace("untrusted data","modified"))
    with pytest.raises(PlanRejected):plan(c,replace(bound,evidence=(bound.evidence[0],altered,*bound.evidence[2:])))
    flags=iter((True,True,True,False))
    with pytest.raises(PlanRejected):plan(c,bound,authorize=lambda *_:next(flags))
