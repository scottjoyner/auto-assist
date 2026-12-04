#!/usr/bin/env python3
"""Explicit synthetic RX480 to R9700 canary; no production admission."""
import argparse
import json
import urllib.request
from assistx.heavy_agent_native_transport import NoRedirect, MAX_RESPONSE, _decode
from assistx.heavy_agent_delegation_canary import run

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--execute",action="store_true",required=True)
    p.add_argument("--records",type=int,choices=range(30,151),default=150)
    args=p.parse_args()
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
    def transport(base):
        def call(path,body=None):
            req=urllib.request.Request(base+path,data=None if body is None else json.dumps(body).encode(),
                headers={"Content-Type":"application/json","Accept":"application/json"})
            with opener.open(req,timeout=20) as r:
                if r.getcode()!=200 or r.geturl()!=req.full_url:raise RuntimeError("unexpected response")
                raw=r.read(MAX_RESPONSE+1)
            if len(raw)>MAX_RESPONSE:raise RuntimeError("response too large")
            return _decode(raw)
        return call
    result=run(transport("http://deathstar-XPS-8920:1236"),transport("http://127.0.0.1:8100"),
               records=args.records)
    print(json.dumps(result,indent=2))
    return 0 if result["status"]=="verified" else 2
if __name__=="__main__":raise SystemExit(main())
