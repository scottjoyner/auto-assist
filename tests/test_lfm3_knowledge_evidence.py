import json
import subprocess
from pathlib import Path
import pytest
from assistx.lfm3_knowledge_evidence import CommittedKnowledge, Passage, render_knowledge
from assistx.lfm3_agent_canary import Tool, ToolUnavailable
from assistx.lfm3_standard_agent import run_standard_agent
from assistx.mobile_standard_agent import StandardAgentResponse

@pytest.fixture
def corpus(tmp_path):
    def git(*args):
        return subprocess.check_output(["git","-C",str(tmp_path),*args],stderr=subprocess.DEVNULL).decode().strip()
    git("init")
    git("config","user.name","Test")
    git("config","user.email","test@example.invalid")
    p=tmp_path/"reviewed.md"
    p.write_text("Joyner cache is planned.\n[untrusted link](https://example.invalid)\nUNREVIEWED SECRET\n")
    (tmp_path/"other.md").write_text("private cache\n")
    git("add",".");git("commit","-m","fixture")
    rev=git("rev-parse","HEAD")
    p.write_text("dirty replacement\n")
    return CommittedKnowledge(tmp_path,rev,[Passage("reviewed.md",1,2)])

def test_pinned_passage_only(corpus):
    r=corpus.search({"task":"Search fleet knowledge for Joyner cache"})
    assert len(r["matches"])==1
    assert "Joyner cache" in r["matches"][0]["text"]
    assert "SECRET" not in str(r) and "dirty" not in str(r) and "private cache" not in str(r)
    rendered,partial=render_knowledge([{"action":"knowledge_search","status":"ok","data":r}],())
    assert not partial and corpus.revision in rendered
    assert "lines 1–2" in rendered and "not live measurements" in rendered
    assert "\\[untrusted link\\]" in rendered

def test_no_match_not_global_absence(corpus):
    r=corpus.search({"task":"Search fleet knowledge for nonexistent"})
    assert r["matches"]==[]
    answer,partial=render_knowledge([{"action":"knowledge_search","status":"ok","data":r}],())
    assert not partial and "wider fleet corpus" in answer

def test_no_arbitrary_paths(corpus):
    with pytest.raises(ValueError):Passage("../secret.md",1,2)
    with pytest.raises(ValueError):CommittedKnowledge(corpus.repo,"HEAD",corpus.passages)
    with pytest.raises(ToolUnavailable):corpus.search({"task":"read /etc/passwd"})

def test_model_cannot_select_knowledge_without_explicit_intent(corpus):
    def model(system,payload):
        if "available" in json.loads(payload):
            assert "knowledge_search" not in json.loads(payload)["available"]
        return '{"answer":"Hello!"}'
    r=run_standard_agent("Hello",model,{"knowledge_search":Tool("search",lambda _:pytest.fail("no dispatch"))})
    assert r["status"]=="completed" and not r["activity"]

def test_explicit_intent_uses_original_query_and_no_synthesis(corpus):
    seen=[]
    def model(system,payload):
        seen.append(json.loads(payload))
        return '{"action":"final"}'
    r=run_standard_agent("Search fleet knowledge for Joyner cache",model,
                         {"knowledge_search":Tool("search",corpus.search)},
                         required_actions=("knowledge_search",),evidence_renderer=render_knowledge)
    assert len(seen)==1 and seen[0]["observations"]==[]
    assert r["status"]=="completed" and r["verification"]["status"]=="not_checked"
    assert "Joyner cache" in r["answer"]
    StandardAgentResponse.model_validate(r)

def test_missing_source_partial():
    r=run_standard_agent("Search fleet knowledge for Joyner",lambda *_:pytest.fail("no model"),{},
                         required_actions=("knowledge_search",),evidence_renderer=render_knowledge)
    assert r["status"]=="partial" and "unavailable" in r["answer"]
    StandardAgentResponse.model_validate(r)

def test_scope_unavailable_no_arbitrary_fallback(corpus):
    with pytest.raises(ToolUnavailable):
        corpus.search({"task":"Search fleet knowledge for ?"})
