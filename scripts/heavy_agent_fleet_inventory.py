#!/usr/bin/env python3
"""Observe only explicit fleet nodes and previously known inference ports."""
from concurrent.futures import ThreadPoolExecutor
import json
import subprocess
import urllib.request
from assistx.heavy_agent_inventory import Lane,observe,assess
from assistx.heavy_agent_native_transport import NoRedirect

PEERS={
    "deathstar-XPS-8920":("deathstar",(1236,)),
    "scott-Lenovo-ideapad-330S-15IKB":("lenovo",(1234,1236)),
    "scott-OptiPlex-9030-AIO":("optiplex",(1234,1236)),
    "xwing":("xwing",(1234,1238,1239)),
    "joyner":("joyner",(1234,1236)),
    "Scott’s MacBook Air":("macbook-air",(1234,)),
    "destroyer":("destroyer",(1234,1236)),
    "BEELINK-RYZEN-7-MINI-PC":("beelink",()),
}
POLICY={"x1-370":3,"deathstar":1,"lenovo":2,"optiplex":2,"xwing":1,
        "joyner":2,"macbook-air":1,"destroyer":1,"beelink":0}

def fetch(lane,path):
    if path not in ("/v1/models","/slots","/api/v1/models"):raise ValueError("unsupported probe")
    url=lane.base+path
    op=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
    with op.open(url,timeout=3) as r:
        if r.getcode()!=200 or r.geturl()!=url:raise ValueError("unexpected response")
        raw=r.read(1048577)
    if len(raw)>1048576:raise ValueError("response limit")
    return raw

def main():
    status=json.loads(subprocess.check_output(["tailscale","status","--json"],timeout=5))
    lanes=[Lane("x1-370",p,f"http://127.0.0.1:{p}") for p in (8100,19181,1234)]
    presence={"x1-370":True};found=set()
    for p in status["Peer"].values():
        name=p.get("HostName")
        if name not in PEERS:continue
        node,ports=PEERS[name]
        if node in found:raise ValueError("ambiguous peer identity")
        found.add(node);presence[node]=p.get("Online")
        if presence[node] is not True:continue
        ips=[ip for ip in p.get("TailscaleIPs",[]) if ":" not in ip]
        if len(ips)!=1:continue
        lanes.extend(Lane(node,port,f"http://{ips[0]}:{port}") for port in ports)
    with ThreadPoolExecutor(max_workers=8) as pool:
        rows=list(pool.map(lambda lane:observe(lane,fetch),lanes))
    print(json.dumps(assess(rows,POLICY,presence),indent=2))
if __name__=="__main__":main()
