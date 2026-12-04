#!/usr/bin/env python3
"""Read-only observation of four explicitly configured fleet lanes."""
import json
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from assistx.heavy_agent_endpoint_usage import Endpoint,observe
from assistx.heavy_agent_native_transport import NoRedirect

ENDPOINTS=(
    Endpoint("x1-370","bonsai-r9700","http://127.0.0.1:8100","bonsai2-27b-r9700",True),
    Endpoint("x1-370","lfm3-cpu","http://127.0.0.1:19181","lfm3-1.7b-x1-fast",True),
    Endpoint("deathstar","lfm3-rx480","http://deathstar-XPS-8920:1236","deathstar-lfm3-1.7b-rx480",True),
    Endpoint("x1-370","ornith","http://127.0.0.1:1234","ornith-1.5-35b-a3b-apex-mtp",False),
)
def fetch(endpoint,path):
    if path not in ("/v1/models","/slots","/metrics"):raise ValueError("unsupported probe")
    url=endpoint.base+path
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
    with opener.open(url,timeout=3) as response:
        if response.getcode()!=200 or response.geturl()!=url:raise ValueError("unexpected response")
        raw=response.read(262145)
    if len(raw)>262144:raise ValueError("response limit")
    return raw

if __name__=="__main__":
    with ThreadPoolExecutor(max_workers=4) as pool:
        rows=list(pool.map(lambda e:observe(e,fetch),ENDPOINTS))
    print(json.dumps({"schema":"fleet-endpoint-observation.v1","scope":"four_configured_lanes",
        "rows":rows,"fleet_wide_coverage":False,"windowed_usage_verified":False,
        "admission_granted":False},indent=2))
