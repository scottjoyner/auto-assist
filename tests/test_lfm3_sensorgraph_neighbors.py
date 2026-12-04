from copy import deepcopy
from dataclasses import replace
import pytest
from assistx.lfm3_sensorgraph_evidence import PagePin,digest
from assistx.lfm3_sensorgraph_neighbors import NeighborEvidence,NeighborGrant
from assistx.lfm3_exact_tools import ExactToolHold

def edge(i):
    a,b=("root",f"n{i:04}") if i%2==0 else (f"n{i:04}","root")
    if i==100:a=b="root"
    return dict(edge_id=f"e{i:04}",from_node=a,to_node=b,
                relationship="related",weight=1.0,evidence_ref="ref")

def fixture(direction="both"):
    rows=[edge(i) for i in range(101)]
    if direction=="out":rows=[r for r in rows if r["from_node"]=="root"]
    if direction=="in":rows=[r for r in rows if r["to_node"]=="root"]
    pages=[];pins=[];cursor=""
    for start in range(0,len(rows),50):
        part=rows[start:start+50];more=start+50<len(rows)
        page=dict(target_node_id="root",direction=direction,results=part,
            next_cursor=part[-1]["edge_id"] if more else None,truncated=more,
            read_only=True,relation="indexed_edge_adjacency_not_causal")
        pins.append(PagePin(cursor,digest(page),len(part)));pages.append(page)
        cursor=page["next_cursor"]
    return NeighborGrant("p","r","archive","root",direction,"related",50,tuple(pins),1000,2000),pages

def run(g,p,auth=lambda *_:True):
    calls=[]
    def read(source,**kw):
        assert source=="archive" and kw==dict(node_id="root",direction=g.direction,relationship="related",limit=50,cursor=g.pages[len(calls)].cursor)
        calls.append(kw["cursor"]);return deepcopy(p[len(calls)-1])
    return NeighborEvidence(authorize=auth,read_neighbors=read,clock=lambda:1500).retrieve("p",g),calls

@pytest.mark.parametrize("direction,count",[("both",101),("in",51),("out",51)])
def test_directional_pinned_adjacency(direction,count):
    g,p=fixture(direction);r,c=run(g,p)
    assert r["edges"]==count and len(r["neighbor_ids"])==count
    assert "root" in r["neighbor_ids"] and r["model_calls"]==0
    assert all(r[k] is False for k in ("endpoint_existence_verified","causal_relationships_verified",
        "live_graph_completeness_verified","freshness_verified","admission_granted"))

@pytest.mark.parametrize("kind",["wrong_endpoint","duplicate","wrong_relationship","cursor","weight","redacted_id","modified","early_end"])
def test_invalid_edges_even_with_recomputed_pins(kind):
    g,p=fixture()
    r=p[1]["results"][0]
    if kind=="wrong_endpoint":r.update(from_node="a",to_node="b")
    if kind=="duplicate":r["edge_id"]="e0049"
    if kind=="wrong_relationship":r["relationship"]="other"
    if kind=="cursor":p[0]["next_cursor"]="e0050"
    if kind=="weight":r["weight"]=True
    if kind=="redacted_id":r["to_node"]="[REDACTED]"
    if kind=="modified":r["evidence_ref"]="changed"
    if kind=="early_end":p[0].update(truncated=False,next_cursor=None)
    # Structural failures must hold even if an owner accidentally pins them.
    if kind!="modified":
        g=replace(g,pages=tuple(PagePin(pin.cursor,digest(page),pin.rows) for pin,page in zip(g.pages,p)))
    with pytest.raises(ExactToolHold):run(g,p)

def test_wrong_direction_and_expired_grant():
    g,p=fixture("out");p[0]["results"][0].update(from_node="other",to_node="root")
    g=replace(g,pages=tuple(PagePin(pin.cursor,digest(page),pin.rows) for pin,page in zip(g.pages,p)))
    with pytest.raises(ExactToolHold):run(g,p)
    with pytest.raises(ExactToolHold):
        NeighborEvidence(authorize=lambda *_:True,read_neighbors=lambda *_:pytest.fail("read"),
                         clock=lambda:2000).retrieve("p",g)

def test_revocation_stops_before_following_page():
    g,p=fixture();calls=[];flags=iter((True,True,True,False))
    def read(*a,**kw):calls.append(kw["cursor"]);return p[0]
    with pytest.raises(ExactToolHold):
        NeighborEvidence(authorize=lambda *_:next(flags),read_neighbors=read,clock=lambda:1500).retrieve("p",g)
    assert calls==[""]

def test_reviewed_server_real_indexed_neighbor_pagination(tmp_path,monkeypatch):
    import importlib.util
    import sqlite3
    from pathlib import Path
    path=Path("/home/scott/.sensorgraft-private/sensorgraph-coord-mcp/server.py")
    if not path.is_file():pytest.skip("reviewed SensorGraph server unavailable")
    db=tmp_path/"edges.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE graph_edges(edge_id TEXT PRIMARY KEY,from_node TEXT,to_node TEXT,relationship TEXT,weight REAL,evidence_ref TEXT)")
        conn.execute("CREATE INDEX edge_out ON graph_edges(from_node,relationship,edge_id)")
        conn.execute("CREATE INDEX edge_in ON graph_edges(to_node,relationship,edge_id)")
        conn.executemany("INSERT INTO graph_edges VALUES(?,?,?,?,?,?)",
            [tuple(edge(i).values()) for i in range(101)])
        conn.executemany("INSERT INTO graph_edges VALUES(?,?,?,?,?,?)",
            [("other","a","b","related",1.0,"ref"),("filtered","root","x","other",1.0,"ref")])
    db.chmod(0o600)
    monkeypatch.setenv("SG_ARCHIVE_DB",str(db))
    spec=importlib.util.spec_from_file_location("reviewed_neighbor_trial",path)
    server=importlib.util.module_from_spec(spec);spec.loader.exec_module(server)
    for direction,count in (("both",101),("out",51),("in",51)):
        g,_=fixture(direction)
        r=NeighborEvidence(authorize=lambda p,x:p=="p" and x==g,
            read_neighbors=lambda source,**kw:server.sg_neighbors(**kw),clock=lambda:1500).retrieve("p",g)
        assert r["edges"]==count and len(r["neighbor_ids"])==count
        assert r["model_calls"]==0

def traversal_fixture():
    from assistx.lfm3_sensorgraph_neighbors import TraversalGrant
    def single(node,edges,request):
        p=dict(target_node_id=node,direction="both",results=edges,next_cursor=None,
               truncated=False,read_only=True,relation="indexed_edge_adjacency_not_causal")
        return NeighborGrant("p",request,"archive",node,"both","related",50,
                             (PagePin("",digest(p),len(edges)),),1000,2000),p
    e=dict(edge_id="e1",from_node="root",to_node="child",relationship="related",weight=1,evidence_ref="ref")
    f=dict(edge_id="e2",from_node="child",to_node="leaf",relationship="related",weight=1,evidence_ref="ref")
    a,p=single("root",[e],"first")
    b,q=single("child",[e,f],"second")
    return TraversalGrant("p","walk","archive","root",2,(a,b)),{"root":p,"child":q}

def test_bounded_traversal_deduplicates_and_does_not_expand_frontier():
    from assistx.lfm3_sensorgraph_neighbors import BoundedTraversal
    g,p=traversal_fixture();calls=[]
    def read(source,**kw):calls.append(kw["node_id"]);return p[kw["node_id"]]
    r=BoundedTraversal(authorize=lambda *_:True,read_neighbors=read,clock=lambda:1500).retrieve("p",g)
    assert calls==["root","child"] and len(r["edges"])==2
    assert {n["node_id"]:(n["depth"],n["expanded"]) for n in r["discovered_nodes"]}=={
        "root":(0,True),"child":(1,True),"leaf":(2,False)}
    assert not r["live_graph_completeness_verified"] and not r["causal_relationships_verified"]

def test_traversal_rejects_unreachable_or_over_depth_without_read():
    from assistx.lfm3_sensorgraph_neighbors import BoundedTraversal
    g,p=traversal_fixture()
    for bad in (replace(g,max_hops=1),replace(g,expansions=(g.expansions[0],replace(g.expansions[1],node_id="stranger")))):
        calls=[]
        def read(source,**kw):calls.append(kw["node_id"]);return p[kw["node_id"]]
        with pytest.raises(ExactToolHold):BoundedTraversal(authorize=lambda *_:True,read_neighbors=read,clock=lambda:1500).retrieve("p",bad)
        assert calls==["root"]

def test_traversal_rejects_conflicting_edge_projections_and_subgrant_denial():
    from assistx.lfm3_sensorgraph_neighbors import BoundedTraversal
    g,p=traversal_fixture()
    p=deepcopy(p);p["child"]["results"][0]["weight"]=2
    b=replace(g.expansions[1],pages=(PagePin("",digest(p["child"]),2),))
    bad=replace(g,expansions=(g.expansions[0],b))
    with pytest.raises(ExactToolHold):
        BoundedTraversal(authorize=lambda *_:True,read_neighbors=lambda source,**kw:p[kw["node_id"]],clock=lambda:1500).retrieve("p",bad)
    calls=[]
    def read(source,**kw):calls.append(kw["node_id"]);return p[kw["node_id"]]
    with pytest.raises(ExactToolHold):
        BoundedTraversal(authorize=lambda principal,grant:grant!=g.expansions[1],read_neighbors=read,clock=lambda:1500).retrieve("p",g)
    assert calls==["root"]
