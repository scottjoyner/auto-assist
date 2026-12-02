#!/usr/bin/env python3
import json
from assistx.lfm3_agent_canary import Tool
from assistx.lfm3_standard_agent import run_standard_agent
from assistx.mobile_standard_agent import StandardAgentResponse
from assistx.lfm3_fleet_evidence import operational_requirements, render_fleet_report
from lfm3_agent_readonly_probe import CONTROLLER, complete
from lfm3_standard_agent_probe import full_fleet_status, runtime_health, sync_receipts

tools = {"fleet_status": Tool("Read online and offline tailnet nodes",full_fleet_status),
         "runtime_health": Tool("Check configured inference HTTP health",runtime_health),
         "sync_receipts": Tool("Read authenticated server location receipt summary",sync_receipts)}
for query in ("Give me a fleet-wide status update.",
              "Give me a fleet-wide update including sync queues, delivery acknowledgements and device battery."):
    r=run_standard_agent(query,lambda s,q:complete(CONTROLLER,s,q),tools,
                         required_actions=operational_requirements(query),evidence_renderer=render_fleet_report)
    StandardAgentResponse.model_validate(r)
    print(json.dumps({"query":query,**r}),flush=True)
