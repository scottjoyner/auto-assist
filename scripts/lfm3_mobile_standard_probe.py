#!/usr/bin/env python3
"""Isolated in-process HTTP gateway proof; no listener or production credentials."""
import json
import os
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.testclient import TestClient

from assistx.mobile_agent_routes import register_mobile_agent_routes
from assistx.lfm3_agent_canary import Tool
from assistx.lfm3_standard_agent import run_standard_agent
from assistx.lfm3_agent_verification import verify_integer_range
from lfm3_standard_agent_probe import runtime_health, delegate_standard, full_fleet_status, sync_receipts
from assistx.lfm3_fleet_evidence import operational_requirements, render_fleet_report
from lfm3_agent_readonly_probe import CONTROLLER, complete, fleet_status


def main():
    os.environ.update({
        "TRUSTED_AUTH_HEADER": "Tailscale-User-Login",
        "KIPNERTER_TAILNET_ALLOWED_LOGINS": "isolated-probe@example.test",
        "KIPNERTER_STANDARD_AGENT_ALLOWED_LOGINS": "isolated-probe@example.test",
        "KIPNERTER_STANDARD_AGENT_CANARY": "1",
    })
    tools = {
        "fleet_status": Tool("Read online and offline tailnet node names", full_fleet_status),
        "runtime_health": Tool("Check configured inference endpoint HTTP health", runtime_health),
        "delegate": Tool("Ask pinned worker for a complex answer", delegate_standard),
        "sync_receipts": Tool("Read aggregate server receipt summary", sync_receipts),
    }
    def runner(query):
        return run_standard_agent(query, lambda s,q: complete(CONTROLLER,s,q),
                                  tools, verifier=verify_integer_range,
                                  required_actions=operational_requirements(query),
                                  evidence_renderer=render_fleet_report)
    def auth(request, credentials):
        raise HTTPException(401)
    app = FastAPI()
    router = APIRouter()
    register_mobile_agent_routes(router, auth, standard_runner=runner)
    app.include_router(router)
    header = {"Tailscale-User-Login":"isolated-probe@example.test"}
    with TestClient(app) as client:
        path = "/api/v1/agent/standard/responses"
        caps = client.get("/api/v1/agent/standard/capabilities", headers=header)
        assert caps.status_code == 200 and caps.json()["available"] is True
        assert client.post(path, json={"query":"Hi"}).status_code == 401
        assert client.post(path, headers=header, json={"query":"Hi","tools":["shell"]}).status_code == 422
        for query in ["Hello!",
                      "Give me a fleet-wide status update.",
                      "Give me a fleet-wide update including sync queues and delivery acknowledgements.",
                      "Check both which fleet nodes are online and the health of the configured inference endpoints.",
                      "Check inference endpoint health and delegate this calculation to the other worker: sum integers 1 to 100."]:
            response = client.post(path, headers=header, json={"query":query})
            print(json.dumps({"http":response.status_code,"query":query,"response":response.json()}),flush=True)
            assert response.status_code == 200
            body=response.json()
            if "fleet-wide update including" in query:
                assert body["status"] == "partial"
                assert {x["action"] for x in body["activity"]} == {"fleet_status","runtime_health","sync_receipts"}
                assert "Per-device delivery acknowledgements" in body["answer"]
            else:
                assert body["status"] == "completed"
            if "sum integers" in query:
                assert body["verification"]["status"] == "verified" and "5,050" in body["answer"]
            if "both which" in query:
                assert {x["action"] for x in body["activity"]} == {"fleet_status","runtime_health"}
        os.environ["KIPNERTER_STANDARD_AGENT_CANARY"] = "0"
        assert client.post(path, headers=header, json={"query":"Hi"}).status_code == 503
        print("PASS: isolated HTTP route, five live responses, authorization, override rejection and disabled state",flush=True)

if __name__ == "__main__":
    main()
