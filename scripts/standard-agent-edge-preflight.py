#!/usr/bin/env python3
"""Inspect exact route mappings only. Never modify Serve or issue agent requests."""
import argparse
import json
import subprocess
import sys

PATHS = (
    "/health",
    "/api/v1/auth/whoami",
    "/api/v1/agent/standard/capabilities",
    "/api/v1/agent/standard/responses",
)

def inspect_edge(document, authority, api_port=8000):
    web = document.get("Web", {})
    handlers = web.get(authority, {}).get("Handlers", {})
    root = handlers.get("/", {}).get("Proxy", "")
    backend = f"http://127.0.0.1:{api_port}"
    paths = {}
    for path in PATHS:
        item = handlers.get(path)
        paths[path] = ("missing" if item is None else
                       "exact" if item == {"Proxy": backend + path} else "conflict")
    # The root of the gateway must not publish the whole AssistX backend.
    from urllib.parse import urlsplit
    parsed = urlsplit(root)
    root_safe = not (parsed.hostname in {"localhost","127.0.0.1","::1"} and parsed.port == api_port)
    funnel_safe = not bool(document.get("AllowFunnel", {}).get(authority))
    return {"paths":paths,"root_safe":root_safe,"funnel_safe":funnel_safe,
            "edge_mapping_ready":root_safe and funnel_safe and all(x=="exact" for x in paths.values())}

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serve-port",type=int,default=8443)
    parser.add_argument("--api-port",type=int,default=8000)
    args=parser.parse_args()
    try:
        status=json.loads(subprocess.check_output(["tailscale","status","--json"],timeout=5))
        dns=status["Self"]["DNSName"].rstrip(".")
        if not dns or not 1<=args.serve_port<=65535 or not 1<=args.api_port<=65535:
            raise ValueError("invalid authority")
        document=json.loads(subprocess.check_output(["tailscale","serve","status","--json"],timeout=5))
        report=inspect_edge(document,f"{dns}:{args.serve_port}",args.api_port)
    except Exception:
        print(json.dumps({"edge_mapping_ready":False,"error":"observation_unavailable"}))
        return 2
    print(json.dumps(report,indent=2))
    # Mapping readiness is not deployment, admission or identity acceptance.
    return 0 if report["edge_mapping_ready"] else 2

if __name__=="__main__":
    sys.exit(main())
