#!/usr/bin/env python3
"""Single-shot read-only standard response canary; no deployment."""
import json
import os
import subprocess
from pathlib import Path
import urllib.request
from lfm3_agent_readonly_probe import CONTROLLER, WORKER, complete, delegate, fleet_status
from assistx.lfm3_agent_canary import Tool
from assistx.lfm3_standard_agent import run_standard_agent
from assistx.lfm3_agent_verification import integer_range_task, verify_integer_range, parse_integer_result
from assistx.lfm3_fleet_evidence import fleet_presence, fetch_receipts, operational_requirements, render_fleet_report
from assistx.lfm3_agent_canary import ToolUnavailable

def full_fleet_status(_):
    raw = subprocess.check_output(["tailscale","status","--json"], timeout=5)
    return fleet_presence(json.loads(raw))


def sync_receipts(_):
    base = os.getenv("LFM3_CANARY_RECEIPT_BASE_URL")
    secret_file = os.getenv("LFM3_CANARY_RECEIPT_SECRET_FILE")
    if not base or not secret_file:
        raise ToolUnavailable("transport")
    return fetch_receipts(base, Path(secret_file).read_bytes().strip())


def runtime_health(_):
    observed = []
    for name, (url, alias) in (("controller", CONTROLLER), ("worker", WORKER)):
        try:
            with urllib.request.urlopen(url + "/health", timeout=3) as res:
                health = json.loads(res.read(4096))
            status = "healthy" if health.get("status") == "ok" else "unverified"
        except Exception:
            status = "unreachable"
        observed.append({"role": name, "configured_model": alias, "health": status})
    return {"source":"HTTP health only; not admission or model identity", "endpoints": observed}

def delegate_standard(args):
    task = integer_range_task(args["task"])
    if task is None:
        return delegate(args)
    first, last, _, _ = task
    value = parse_integer_result(complete(
        WORKER,
        "Return only JSON with the integer_result integer. For an inclusive integer sum, use count = last - first + 1, and sum = count * (first + last) / 2.",
        f"Compute the inclusive sum of every integer from {first} through {last}.",
        integer_result=True,
    ))
    return {"integer_result": value, "model": WORKER[1]}


if __name__ == "__main__":
    tools = {"fleet_status": Tool("Read online fleet node names", fleet_status),
             "runtime_health": Tool("Check configured inference endpoint HTTP health", runtime_health),
             "delegate": Tool("Ask pinned worker for a complex answer", delegate_standard)}
    for query in ["Hello!", "Which fleet nodes are online right now?",
                  "Check both which fleet nodes are online and the health of the configured inference endpoints.",
                  "Check inference endpoint health and delegate this calculation to the other worker: sum integers 1 to 100.",
                  "Give me the equation for the mass of a nonrotating black hole in terms of Schwarzschild radius."]:
        result = run_standard_agent(query, lambda s,q:complete(CONTROLLER,s,q), tools, verifier=verify_integer_range)
        print(json.dumps({"query":query, **result}), flush=True)
