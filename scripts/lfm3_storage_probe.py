#!/usr/bin/env python3
"""Isolated HTTP gateway with actual read-only storage evidence and live LFM3."""
import os
import json
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.testclient import TestClient
from assistx.lfm3_storage_evidence import collect_storage
from assistx.lfm3_fleet_evidence import operational_requirements, render_fleet_report
from assistx.lfm3_standard_agent import Limits, run_standard_agent
from assistx.lfm3_agent_canary import Tool
from assistx.mobile_agent_routes import register_mobile_agent_routes
from lfm3_agent_readonly_probe import CONTROLLER, complete
from lfm3_standard_agent_probe import full_fleet_status, runtime_health, sync_receipts

def main():
    os.environ.update({"TRUSTED_AUTH_HEADER":"Tailscale-User-Login",
        "KIPNERTER_TAILNET_ALLOWED_LOGINS":"isolated-probe@example.test",
        "KIPNERTER_STANDARD_AGENT_ALLOWED_LOGINS":"isolated-probe@example.test",
        "KIPNERTER_STANDARD_AGENT_CANARY":"1"})
    tools={"storage_inventory":Tool("Check fixed local storage mountpoints",collect_storage),
           "fleet_status":Tool("Read fleet presence",full_fleet_status),
           "runtime_health":Tool("Read configured inference health",runtime_health),
           "sync_receipts":Tool("Read aggregate server receipts",sync_receipts)}
    def runner(q):
        required=operational_requirements(q)
        return run_standard_agent(q,lambda s,p:complete(CONTROLLER,s,p),tools,
            limits=Limits(max_tools=max(3,len(required))),
            required_actions=required,evidence_renderer=render_fleet_report)
    def auth(request,credentials):raise HTTPException(401)
    app=FastAPI();router=APIRouter()
    register_mobile_agent_routes(router,auth,standard_runner=runner)
    app.include_router(router)
    with TestClient(app) as c:
        for q in ("Check NAS health","Give me a fleet-wide status update including storage",
                  "Give me a fleet-wide update including storage and sync queues"):
            r=c.post("/api/v1/agent/standard/responses",headers={"Tailscale-User-Login":"isolated-probe@example.test"},json={"query":q})
            body=r.json()
            print(json.dumps({"http":r.status_code,"query":q,"response":body}),flush=True)
            assert r.status_code==200
            assert {x["action"] for x in body["activity"]}==set(operational_requirements(q))
            assert body["status"] in ("completed","partial")
if __name__=="__main__":main()
