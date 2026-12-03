from dataclasses import replace
import hashlib,json
import pytest
from assistx.heavy_agent_graph_codec import encode_page,decode_page
from assistx.heavy_agent_graph_context import pack_projection
from assistx.heavy_agent_supervisor import PlanRejected
from assistx.lfm3_sensorgraph_evidence import canonical
from test_heavy_agent_graph_capture_context import fixture,bind

@pytest.mark.parametrize("kind",["trace","neighbor"])
def test_roundtrip_every_page_and_prompt_provenance(kind):
    g,c,a,b,r=fixture(kind)
    bound=bind(g,c,a,b,r)
    packed=pack_projection(c,bound,(),lambda w:len(w.prompt.encode()),
        context_limit=100000,principal="p",authorize=lambda *_:True,clock=lambda:1500,graph_encoding=True)
    payload=json.loads(packed.work.prompt.split("\n",1)[1])
    by_id={e.evidence_id:e for e in bound.evidence}
    assert set(packed.included)==set(by_id)
    for item in payload["evidence_data"]:
        original=by_id[item["evidence_id"]]
        raw=decode_page(item["content"]) if item["content_encoding"]=="graph-columnar.v1" else canonical(item["content"]).decode()
        assert raw==original.content
        assert hashlib.sha256(raw.encode()).hexdigest()==item["content_sha256"]

def test_empty_and_mixed_type_constants_preserved():
    page={"schema":"graph-context-page.v1","rows":2,"projection":{"results":[{"x":1,"y":"é\n"},{"x":True,"y":"é\n"}]}}
    raw=canonical(page).decode()
    enc=encode_page(raw)
    assert enc["columns"]==["x"] and enc["constant_fields"]=={"y":"é\n"}
    assert decode_page(enc)==raw
    page.update(rows=0,projection={"results":[]})
    assert decode_page(encode_page(canonical(page).decode()))==canonical(page).decode()

def test_bad_column_shapes_rejected():
    raw=canonical({"schema":"graph-context-page.v1","rows":2,"projection":{"results":[{"x":1},{"x":2}]}}).decode()
    enc=encode_page(raw)
    for bad in ({**enc,"columns":["x","x"]},{**enc,"constant_fields":{"x":1}},{**enc,"rows":[[1]]}):
        with pytest.raises(PlanRejected):decode_page(bad)

def test_auto_selects_measured_lower_cost_and_keeps_full_on_tie():
    g,c,a,b,r=fixture()
    bound=bind(g,c,a,b,r)
    from assistx.heavy_agent_graph_context import pack_projection
    for full,compact,expected in ((5000,2000,"columnar"),(2000,2500,"full"),(2000,2000,"full")):
        seen=[]
        def count(w):
            is_compact="graph-columnar.v1" in w.prompt.split("\n",1)[0]
            seen.append(is_compact)
            return compact if is_compact else full
        p=pack_projection(c,bound,(),count,context_limit=4096,principal="p",
                          authorize=lambda *_:True,clock=lambda:1500,graph_encoding="auto")
        assert p.graph_encoding==expected and seen==[False,True]
        assert set(p.included)==set(bound.assignment.required_evidence_ids)

def test_auto_does_not_hide_tokenizer_failure():
    g,c,a,b,r=fixture();bound=bind(g,c,a,b,r)
    def count(w):
        if "graph-columnar.v1" in w.prompt.split("\n",1)[0]:raise RuntimeError("transport")
        return 2000
    with pytest.raises(PlanRejected):
        pack_projection(c,bound,(),count,context_limit=4096,principal="p",
                        authorize=lambda *_:True,clock=lambda:1500,graph_encoding="auto")
