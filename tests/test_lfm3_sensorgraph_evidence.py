from copy import deepcopy
from dataclasses import replace
import pytest
from assistx.lfm3_sensorgraph_evidence import TraceEvidence,TraceGrant,PagePin,digest
from assistx.lfm3_exact_tools import ExactToolHold

def row(i):
    return dict(node_id=f"n{i:04}",trace_id="trace-1",span_id="span",trace_name="trace",
      trace_kind="test",source_type="synthetic",timestamp_utc_unverified="",status="ok",
      node_type="observation",message="untrusted data",message_truncated=False,
      message_untrusted=True,feature_or_embedding_returned=False)

def page(start,end,more):
    return {"results":[row(i) for i in range(start,end)],"next_cursor":f"n{end-1:04}" if more else None,
            "truncated":more,"read_only":True,"scanned_scope":"trace_id=<pinned>"}

def fixture():
    pages=[page(0,50,True),page(50,100,True),page(100,101,False)]
    pages[-1]["results"][0]["message_truncated"]=True
    pins=tuple(PagePin(c,digest(p),len(p["results"])) for c,p in zip(("","n0049","n0099"),pages))
    return TraceGrant("p","r","archive","trace-1",50,pins,1000,2000),pages

def run(g,pages,auth=lambda *_:True):
    calls=[]
    def read(source,**kw):
        assert source=="archive" and kw["key"]=="trace_id" and kw["value"]=="trace-1" and kw["limit"]==50
        calls.append(kw["cursor"])
        return deepcopy(pages[len(calls)-1])
    out=TraceEvidence(authorize=auth,read_slice=read,clock=lambda:1500).retrieve("p",g)
    return out,calls

def test_complete_pinned_projection_is_not_live_graph_truth():
    g,p=fixture();r,c=run(g,p)
    assert c==["","n0049","n0099"] and r["rows"]==101 and r["truncated_messages"]==1
    assert r["status"]=="verified_against_pinned_projection" and r["model_calls"]==0
    assert not r["raw_message_completeness_verified"] and not r["live_graph_completeness_verified"] and not r["freshness_verified"]

@pytest.mark.parametrize("kind",["wrong_trace","duplicate","cursor","modified","early_end","untrusted_flag"])
def test_page_drift_is_rejected(kind):
    g,p=fixture()
    if kind=="wrong_trace":p[1]["results"][0]["trace_id"]="other"
    if kind=="duplicate":p[1]["results"][0]["node_id"]="n0049"
    if kind=="cursor":p[0]["next_cursor"]="n0050"
    if kind=="modified":p[1]["results"][0]["message"]="changed"
    if kind=="early_end":p[0].update(truncated=False,next_cursor=None)
    if kind=="untrusted_flag":p[1]["results"][0]["message_untrusted"]=False
    with pytest.raises(ExactToolHold):run(g,p)

def test_revocation_stops_before_next_page():
    g,p=fixture();calls=[]
    flags=iter((True,True,True,False))
    def read(*a,**kw):calls.append(kw["cursor"]);return p[0]
    with pytest.raises(ExactToolHold):
        TraceEvidence(authorize=lambda *_:next(flags),read_slice=read,clock=lambda:1500).retrieve("p",g)
    assert calls==[""]

def test_no_arbitrary_source_or_unbounded_pages():
    g,p=fixture()
    with pytest.raises(ExactToolHold):replace(g,pages=g.pages*11)
    with pytest.raises(ExactToolHold):
        TraceEvidence(authorize=lambda *_:True,read_slice=lambda *_:pytest.fail("read"),clock=lambda:2000).retrieve("p",g)

def test_real_reviewed_sensorgraph_read_slice_on_disposable_archive(tmp_path,monkeypatch):
    import importlib.util
    import sqlite3
    from pathlib import Path
    path=Path("/home/scott/.sensorgraft-private/sensorgraph-coord-mcp/server.py")
    if not path.is_file():pytest.skip("reviewed SensorGraph server unavailable")
    db=tmp_path/"synthetic.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE graph_nodes(node_id TEXT PRIMARY KEY,trace_id TEXT,span_id TEXT,trace_name TEXT,trace_kind TEXT,source_type TEXT,timestamp_utc TEXT,status TEXT,message TEXT,node_type TEXT)")
        conn.execute("CREATE INDEX trace_node ON graph_nodes(trace_id,node_id)")
        conn.executemany("INSERT INTO graph_nodes VALUES(?,?,?,?,?,?,?,?,?,?)",[
            (f"n{i:04}","trace-1","span","trace","test","synthetic","","ok","untrusted data","observation") for i in range(101)])
        conn.execute("INSERT INTO graph_nodes VALUES(?,?,?,?,?,?,?,?,?,?)",("other","other-trace","span","trace","test","synthetic","","ok","distractor","observation"))
        conn.execute("UPDATE graph_nodes SET message=? WHERE node_id='n0100'",("a"*500,))
    db.chmod(0o600)
    monkeypatch.setenv("SG_ARCHIVE_DB",str(db))
    spec=importlib.util.spec_from_file_location("reviewed_sensorgraph_trial",path)
    server=importlib.util.module_from_spec(spec);spec.loader.exec_module(server)
    g,pages=fixture()
    pages[-1]["results"][0]["message"]="a"*400
    g=replace(g,pages=tuple(PagePin(p.cursor,digest(d),p.rows) for p,d in zip(g.pages,pages)))
    result=TraceEvidence(authorize=lambda principal,grant:principal=="p" and grant==g,
        read_slice=lambda source,**kw:server.sg_read_slice(**kw),clock=lambda:1500).retrieve("p",g)
    assert result["rows"]==101 and result["truncated_messages"]==1
    assert result["model_calls"]==0
    assert result["live_graph_completeness_verified"] is False
