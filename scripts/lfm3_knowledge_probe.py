#!/usr/bin/env python3
"""Read-only canary: reviewed snapshot, not general NAS or graph access."""
import json
from assistx.lfm3_agent_canary import Tool
from assistx.lfm3_standard_agent import run_standard_agent
from assistx.lfm3_knowledge_evidence import CommittedKnowledge, Passage, render_knowledge
from assistx.mobile_standard_agent import StandardAgentResponse
from lfm3_agent_readonly_probe import CONTROLLER, complete

# Exact operator-reviewed passages. No dirty checkout reads.
corpus=CommittedKnowledge("/home/scott/knowledge","e3cb5645f3941bc1c1f6fdab0763a839e7069219",[
    Passage("docs/sensorgraph-status-20261130-final.md",55,59),
    Passage("docs/sensorgraph-status-20261130-final.md",60,65),
    Passage("docs/sensorgraph-status-20261130-final.md",69,73),
    Passage("10-Infrastructure/NAS-STORAGE-LANES-AND-DURABILITY.md",114,130),
    Passage("10-Infrastructure/NAS-STORAGE-LANES-AND-DURABILITY.md",160,169),
    Passage("10-Infrastructure/NAS-STORAGE-LANES-AND-DURABILITY.md",190,206),
])
tools={"knowledge_search":Tool("Search the pinned reviewed operational knowledge snapshot",corpus.search)}
for query in ("Search fleet knowledge for Joyner cache",
              "Search sensorgraph knowledge for xwing preflight",
              "Search fleet knowledge for zzznonexistentterm"):
    r=run_standard_agent(query,lambda s,q:complete(CONTROLLER,s,q),tools,
                         required_actions=("knowledge_search",),evidence_renderer=render_knowledge)
    StandardAgentResponse.model_validate(r)
    assert r["status"]=="completed"
    assert r["activity"][0]["action"]=="knowledge_search"
    print(json.dumps({"query":query,**r}),flush=True)
