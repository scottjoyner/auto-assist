#!/usr/bin/env python3
"""Operator-run read-only canary; fixed SSH targets; no production dispatch."""
import json
import subprocess
from assistx.lfm3_compute_evidence import PROBE,collect_compute
from assistx.lfm3_fleet_evidence import operational_requirements,render_fleet_report
from assistx.lfm3_standard_agent import run_standard_agent
from assistx.lfm3_agent_canary import Tool
from assistx.mobile_standard_agent import StandardAgentResponse
from lfm3_agent_readonly_probe import CONTROLLER,complete
from lfm3_standard_agent_probe import full_fleet_status,runtime_health

ROSTER=(
    ("X1-370","x1-370",None),
    ("Deathstar","deathstar-XPS-8920","deathstar-XPS-8920"),
    ("X-Wing","xwing","xwing"),
    ("Joyner","joyner","joyner"),
    ("Lenovo","scott-Lenovo-ideapad-330S-15IKB","scott-Lenovo-ideapad-330S-15IKB"),
    ("OptiPlex","scott-OptiPlex-9030-AIO","scott-OptiPlex-9030-AIO"),
    ("Destroyer","destroyer","destroyer"),
)
def probe(target):
    command=["/usr/bin/python3","-"] if target is None else [
        "/usr/bin/ssh","-T","-o","BatchMode=yes","-o","StrictHostKeyChecking=yes",
        "-o","ForwardAgent=no","-o","ConnectTimeout=3","-o","ConnectionAttempts=1",
        target,"python3 -"]
    raw=subprocess.check_output(command,input=PROBE.encode(),stderr=subprocess.DEVNULL,timeout=5)
    if len(raw)>16384:raise ValueError("oversized")
    return json.loads(raw)

if __name__=="__main__":
    tools={"compute_inventory":Tool("Read bounded Linux compute capacity",lambda a:collect_compute(a,roster=ROSTER,probe=probe)),
           "fleet_status":Tool("Read fleet presence",full_fleet_status),
           "runtime_health":Tool("Read configured inference health",runtime_health)}
    for q in ("Check fleet compute capacity","Give me a fleet-wide status update including compute"):
        r=run_standard_agent(q,lambda s,p:complete(CONTROLLER,s,p),tools,
            required_actions=operational_requirements(q),evidence_renderer=render_fleet_report)
        StandardAgentResponse.model_validate(r)
        print(json.dumps({"query":q,**r}),flush=True)
        assert "compute_inventory" in [x["action"] for x in r["activity"]]
