#!/usr/bin/env python3
"""Operator-invoked, resource-monitored Ornith synthetic qualification."""
import argparse
import json
from pathlib import Path
import time
from threading import Lock
import urllib.request

from assistx.heavy_agent_cgroup_guard import collect_groups
from assistx.heavy_agent_resource_guard import collect, ResourceHold
from assistx.heavy_agent_native_transport import NoRedirect, _decode
from assistx.heavy_agent_lmstudio_canary import run
from assistx.heavy_agent_monitored_canary import run_monitored

MODEL="ornith-1.5-35b-a3b-apex-mtp"
DEVICE="0000:c7:00.0"
BASE="http://127.0.0.1:1234"

def transport(path,body,deadline):
    if path not in ("/api/v1/models","/v1/chat/completions"):
        raise ValueError("unsupported canary endpoint")
    if (body is None)!=(path=="/api/v1/models"):
        raise ValueError("unexpected HTTP method")
    remaining=deadline-time.monotonic()
    if remaining<=0:raise TimeoutError("deadline")
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
    req=urllib.request.Request(BASE+path,data=None if body is None else json.dumps(body).encode(),
        headers={"Content-Type":"application/json","Accept":"application/json"})
    with opener.open(req,timeout=min(remaining,5 if body is None else 120)) as res:
        if res.getcode()!=200 or res.geturl()!=req.full_url:raise RuntimeError("unexpected response")
        raw=res.read(2*1024*1024+1)
    if len(raw)>2*1024*1024 or time.monotonic()>=deadline:raise ResourceHold("response bound")
    return _decode(raw)

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--execute",action="store_true",required=True)
    p.add_argument("--ornith-pid",type=int,required=True)
    p.add_argument("--bonsai-pid",type=int,required=True)
    p.add_argument("--seed",type=int,required=True)
    p.add_argument("--records",type=int,choices=range(30,1921),default=120)
    p.add_argument("--concurrency",type=int,choices=(1,2),default=1)
    p.add_argument("--jobs",type=int,choices=range(1,17),default=None)
    p.add_argument("--output-budget",type=int,choices=(128,256,384,512,768,1024),default=512)
    p.add_argument("--seconds",type=int,choices=range(10,181),default=100)
    p.add_argument("--min-prompt-tokens",type=int,default=1800)
    p.add_argument("--allow-background-swap-in",action="store_true",
        help="Explicit canary-only policy; never modifies production settings")
    a=p.parse_args()
    pids=tuple(sorted((a.ornith_pid,a.bonsai_pid)))
    gpu=Path("/sys/bus/pci/devices")/DEVICE
    def sample():
        return collect(pids,DEVICE),collect_groups(pids)
    lock=Lock()
    attempts=0
    def counted_transport(path,body,deadline):
        nonlocal attempts
        if path=="/v1/chat/completions":
            with lock:attempts+=1
        return transport(path,body,deadline)
    def canary(gate):
        # Low device utilization is an observation, not exclusive custody.
        busy=int((gpu/"gpu_busy_percent").read_text())
        if not 0<=busy<=10:
            return {"status":"hold","stop_reason":"gpu_busy_pre_dispatch",
                    "gpu_busy_percent":busy,"admission_granted":False}
        return run(counted_transport,model=MODEL,seed=a.seed,records=a.records,concurrency=a.concurrency,
            min_prompt_tokens=a.min_prompt_tokens,seconds=a.seconds,jobs=a.jobs,
            output_budget=a.output_budget,before_wave=gate)
    result=run_monitored(canary,sample,allow_background_swap_in=a.allow_background_swap_in,pass_guard=True)
    # Entering a callback is not dispatch proof. A request attempt is not
    # proof that the runtime received or completed it.
    result["inference_request_attempts"]=attempts
    result["dispatch_state"]="no_request_attempted" if attempts==0 else "request_attempted"
    print(json.dumps(result,indent=2))
    return 0 if result["status"]=="verified_canary" else 2

if __name__=="__main__":raise SystemExit(main())
