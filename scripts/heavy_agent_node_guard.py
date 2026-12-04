#!/usr/bin/env python3
"""Read-only SSH resource witness on configured Linux fleet nodes."""
from concurrent.futures import ThreadPoolExecutor
import json
import subprocess
import time
from assistx.heavy_agent_node_guard import parse,assess

HOSTS={"lenovo":"scott-Lenovo-ideapad-330S-15IKB","joyner":"joyner",
       "optiplex":"scott-OptiPlex-9030-AIO","deathstar":"deathstar-XPS-8920",
       "xwing":"xwing"}
PROBE=r"""set -eu
printf 'boot '; cat /proc/sys/kernel/random/boot_id
awk '/^MemAvailable:/{print "available",$2} /^SwapFree:/{print "swap_free",$2}' /proc/meminfo
awk '/^full /{split($2,a,"=");print "psi_full",a[2]}' /proc/pressure/memory
awk '/^pswpin /{print "swap_in",$2} /^pswpout /{print "swap_out",$2}' /proc/vmstat
for p in $(pgrep -x llama-server); do
  start=$(sed 's/^.*) //' /proc/$p/stat | awk '{print $20}')
  swap=$(awk '/^VmSwap:/{print $2}' /proc/$p/status)
  end=$(sed 's/^.*) //' /proc/$p/stat | awk '{print $20}')
  test "$start" = "$end"
  printf 'process %s %s %s\n' "$p" "$start" "$swap"
done
"""
def collect(host):
    before=time.monotonic_ns()
    raw=subprocess.check_output(["ssh","-o","BatchMode=yes","-o","ConnectTimeout=3",
        "-o","StrictHostKeyChecking=yes",host,PROBE],timeout=8,stderr=subprocess.DEVNULL,text=True)
    after=time.monotonic_ns()
    if after-before>5_000_000_000:raise TimeoutError("sample latency")
    return parse(raw,observed_ns=after)
def probe(item):
    node,host=item
    try:
        a=collect(host);time.sleep(2);b=collect(host)
        # Discovery is not a trusted, complete runtime inventory.
        return {"node":node,**assess(a,b)}
    except Exception:
        return {"node":node,"status":"hold","blockers":["resource_telemetry_unavailable"],"admission_granted":False}
if __name__=="__main__":
    with ThreadPoolExecutor(max_workers=5) as pool:
        rows=list(pool.map(probe,HOSTS.items()))
    print(json.dumps({"schema":"heavy-node-resource-observation.v1","nodes":rows,
                      "dispatchable_slots":0,"admission_granted":False},indent=2))
