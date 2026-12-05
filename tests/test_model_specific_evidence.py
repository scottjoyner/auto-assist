from types import SimpleNamespace
import json
import pytest

from assistx import model_specific_evidence as evidence

REV="a"*40
OWNER={"owner_issuer":"issuer","owner_subject":"subject"}


def fixture(monkeypatch):
    grant=evidence.EvidenceGrant("task","claim","agent",7,OWNER["owner_issuer"],OWNER["owner_subject"],
                                 5000,frozenset({"knowledge.read","trace.read","fleet.read"}),REV)
    pin=SimpleNamespace(trace_id="trace-1",principal=grant.principal,request_id="task",
                        expires_at_ms=4000,fingerprint="b"*64)
    claims={**OWNER,"task_id":"task","claim_id":"claim","agent_id":"agent","projection_generation":7,
            "scopes":["context"],"allowed_tools":["knowledge.read","trace.read","fleet.read"]}
    state={**claims,"active":True}
    calls=[]
    allowed={"value":True}
    monkeypatch.setattr(evidence,"read_claim_state",lambda *_:state)
    def assert_claim(_claims,state):
        if state["active"] is not True:
            raise RuntimeError("private failure")
    monkeypatch.setattr(evidence,"assert_claim_matches",assert_claim)
    def knowledge(args):
        calls.append(("knowledge",args))
        return {"revision":REV,"matches":[{"text":"reviewed passage","path":"docs/notes.md","first":1,"last":1}]}
    def trace(principal,grant):
        calls.append(("trace",principal,grant.trace_id))
        return {"status":"verified_against_pinned_projection","grant_sha256":grant.fingerprint,
                "request_id":"task","partitions":[]}
    def compute(timeout):
        calls.append(("compute",timeout))
        return {"nodes":[{"node":"reviewed-node","status":"unavailable"}]}
    kwargs=dict(grant=grant,neo_factory=lambda:None,verifier=SimpleNamespace(decode=lambda *_args,**_kw:claims),
                authorize_grant=lambda *_:allowed["value"],knowledge=SimpleNamespace(revision=REV,search=knowledge),
                trace_reader=SimpleNamespace(retrieve=trace),trace_grants=(pin,),compute_reader=compute,
                clock_ms=lambda:1000,clock=lambda:1)
    return kwargs,claims,state,calls,allowed


def test_exact_reviewed_evidence_sources(monkeypatch):
    kwargs,claims,state,calls,allowed=fixture(monkeypatch)
    reader=evidence.ReviewedEvidenceReader(**kwargs)
    knowledge=json.loads(reader("token","task","knowledge.read","fleet",10))
    assert knowledge["source"]=="reviewed_committed_knowledge"
    assert knowledge["untrusted_data"] is True
    trace=json.loads(reader("token","task","trace.read","trace-1",10))
    assert trace["source"]=="pinned_sensorgraph_projection"
    fleet=json.loads(reader("token","task","fleet.read","compute",10))
    assert fleet["evidence"]["nodes"][0]["status"]=="unavailable"
    assert calls[0]==("knowledge",{"task":"search knowledge for fleet"})
    assert calls[1][2]=="trace-1"


def test_never_searches_unreviewed_trace_or_host(monkeypatch):
    kwargs,claims,state,calls,allowed=fixture(monkeypatch)
    reader=evidence.ReviewedEvidenceReader(**kwargs)
    for tool,query in [("trace.read","MATCH (n) RETURN n"),("trace.read","other"),
                       ("fleet.read","ssh other-host"),("shell.exec","ls")]:
        with pytest.raises(evidence.EvidenceHold):
            reader("token","task",tool,query,10)
    assert not calls


def test_owner_and_tool_scope_denied(monkeypatch):
    kwargs,claims,state,calls,allowed=fixture(monkeypatch)
    reader=evidence.ReviewedEvidenceReader(**kwargs)
    claims["owner_subject"]="different"
    with pytest.raises(evidence.EvidenceHold):
        reader("token","task","knowledge.read","fleet",10)
    claims["owner_subject"]="subject"
    claims["allowed_tools"]=[]
    with pytest.raises(evidence.EvidenceHold):
        reader("token","task","knowledge.read","fleet",10)
    assert not calls


def test_revoked_after_read_withholds_evidence(monkeypatch):
    kwargs,claims,state,calls,allowed=fixture(monkeypatch)
    def revoke(_):
        allowed["value"]=False
        return {"revision":REV,"matches":[{"text":"private"}]}
    kwargs["knowledge"].search=revoke
    reader=evidence.ReviewedEvidenceReader(**kwargs)
    with pytest.raises(evidence.EvidenceHold,match="authority unavailable"):
        reader("token","task","knowledge.read","fleet",10)


def test_wrong_manifest_or_revision_rejected(monkeypatch):
    kwargs,claims,state,calls,allowed=fixture(monkeypatch)
    kwargs["trace_grants"][0].principal="different-owner"
    with pytest.raises(ValueError):
        evidence.ReviewedEvidenceReader(**kwargs)
    kwargs,claims,state,calls,allowed=fixture(monkeypatch)
    kwargs["knowledge"].revision="b"*40
    with pytest.raises(ValueError):
        evidence.ReviewedEvidenceReader(**kwargs)


def test_oversized_evidence_rejected_not_truncated(monkeypatch):
    kwargs,claims,state,calls,allowed=fixture(monkeypatch)
    kwargs["knowledge"].search=lambda _:{"revision":REV,"matches":[{"text":"x"*17000}]}
    reader=evidence.ReviewedEvidenceReader(**kwargs)
    with pytest.raises(evidence.EvidenceHold,match="budget"):
        reader("token","task","knowledge.read","fleet",10)
