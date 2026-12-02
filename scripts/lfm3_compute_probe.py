#!/usr/bin/env python3
"""Operator-run read-only canary; fixed SSH targets; no production dispatch."""
import json
import os
import re
import subprocess
from assistx.lfm3_compute_evidence import PROBE,collect_compute
from assistx.lfm3_fleet_evidence import operational_requirements,render_fleet_report
from assistx.lfm3_standard_agent import run_standard_agent
from assistx.lfm3_agent_canary import Tool
from assistx.mobile_standard_agent import StandardAgentResponse
from lfm3_agent_readonly_probe import CONTROLLER,complete
from lfm3_standard_agent_probe import full_fleet_status,runtime_health

def configured_roster():
    raw = json.loads(os.environ["LFM3_CANARY_COMPUTE_ROSTER_JSON"])
    if not isinstance(raw, list) or not 1 <= len(raw) <= 8:
        raise ValueError("invalid configured roster")
    result = []
    for row in raw:
        if not isinstance(row, list) or len(row) != 3:
            raise ValueError("invalid configured roster row")
        label, expected, target = row
        if not isinstance(label, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}", label):
            raise ValueError("invalid node label")
        for host in (expected, target):
            if host is not None and (not isinstance(host, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}", host)):
                raise ValueError("invalid node hostname")
        if expected is None:
            raise ValueError("expected hostname required")
        result.append((label, expected, target))
    return tuple(result)

def probe(target):
    command=["/usr/bin/python3","-"] if target is None else [
        "/usr/bin/ssh","-T","-o","BatchMode=yes","-o","StrictHostKeyChecking=yes",
        "-o","ForwardAgent=no","-o","ConnectTimeout=3","-o","ConnectionAttempts=1",
        target,"python3 -"]
    raw=subprocess.check_output(command,input=PROBE.encode(),stderr=subprocess.DEVNULL,timeout=5)
    if len(raw)>16384:raise ValueError("oversized")
    return json.loads(raw)

if __name__=="__main__":
    tools={"compute_inventory":Tool("Read bounded Linux compute capacity",lambda a:collect_compute(a,roster=configured_roster(),probe=probe)),
           "fleet_status":Tool("Read fleet presence",full_fleet_status),
           "runtime_health":Tool("Read configured inference health",runtime_health)}
    for q in ("Check fleet compute capacity","Give me a fleet-wide status update including compute"):
        r=run_standard_agent(q,lambda s,p:complete(CONTROLLER,s,p),tools,
            required_actions=operational_requirements(q),evidence_renderer=render_fleet_report)
        StandardAgentResponse.model_validate(r)
        print(json.dumps({"query":q,**r}),flush=True)
        assert "compute_inventory" in [x["action"] for x in r["activity"]]
