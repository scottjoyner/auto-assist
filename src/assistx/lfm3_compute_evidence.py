"""Bounded read-only Linux compute observation via a trusted collector.

The operator supplies the fixed roster and transport. No user/model-selected
host, command or path, credentials, workload dispatch or admission changes.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import re
import subprocess

# Static program; no remote file is created. No environment or process command
# lines are collected. GPU readings are only those exposed by the kernel.
PROBE = r'''
import glob,json,os,socket
from pathlib import Path
m={}
for line in Path("/proc/meminfo").read_text().splitlines():
    key,_,value=line.partition(":")
    if key in ("MemTotal","MemAvailable","SwapTotal","SwapFree"):
        m[key]=int(value.split()[0])*1024
g=[]
for p in sorted(glob.glob("/sys/class/drm/card[0-9]*/device")):
    d=Path(p)
    def read(k):
        try:return (d/k).read_text().strip()
        except OSError:return None
    vendor,device=read("vendor"),read("device")
    if not vendor or not device:continue
    def number(k):
        try:return int(read(k))
        except (ValueError,TypeError):return None
    g.append({"vendor":vendor,"device":device,"vram_total":number("mem_info_vram_total"),
              "vram_used":number("mem_info_vram_used"),"busy":number("gpu_busy_percent")})
print(json.dumps({"hostname":socket.gethostname(),"memory":m,"logical_cpus":os.cpu_count(),
                  "load1":os.getloadavg()[0],"gpus":g},allow_nan=False))
'''

def compute_intent(query):
    return bool(re.fullmatch(r"\s*(?:check|show|report|give me) (?:the )?(?:fleet )?(?:compute(?: capacity| inventory| status| health)?|gpu(?: utilization| status| inventory)?|memory(?: usage| status)?)[.?!]?\s*",query,re.I))

def validate_sample(raw, expected):
    if not isinstance(raw,dict) or raw.get("hostname","").casefold()!=expected.casefold():
        raise ValueError("identity mismatch")
    m=raw["memory"]
    if set(m)!={"MemTotal","MemAvailable","SwapTotal","SwapFree"} or any(type(v) is not int or not 0<=v<=2**63-1 for v in m.values()):
        raise ValueError("memory")
    if not 0<m["MemTotal"] or m["MemAvailable"]>m["MemTotal"] or m["SwapFree"]>m["SwapTotal"]:
        raise ValueError("memory range")
    cpus,load=raw["logical_cpus"],raw["load1"]
    if type(cpus) is not int or not 1<=cpus<=4096 or type(load) not in (int,float) or not 0<=load<=100000:
        raise ValueError("cpu")
    gpus=raw["gpus"]
    if not isinstance(gpus,list) or len(gpus)>8:
        raise ValueError("gpu count")
    safe=[]
    for g in gpus:
        if not all(isinstance(g.get(k),str) and re.fullmatch(r"0x[0-9a-fA-F]{4}",g[k]) for k in ("vendor","device")):
            raise ValueError("pci identity")
        total,used,busy=(g.get(k) for k in ("vram_total","vram_used","busy"))
        if any(v is not None and (type(v) is not int or not 0<=v<=2**63-1) for v in (total,used,busy)):
            raise ValueError("gpu value")
        if (total is not None and used is not None and used>total) or (busy is not None and busy>100):
            raise ValueError("gpu range")
        safe.append({"pci":g["vendor"]+":"+g["device"],"vram_total":total,"vram_used":used,"busy":busy})
    return {"memory":dict(m),"logical_cpus":cpus,"load1":load,"gpus":safe}

def collect_compute(_args, *, roster, probe):
    """Fixed roster (label, expected hostname, transport target); max eight."""
    roster=tuple(roster)
    if not 1<=len(roster)<=8 or len({r[0] for r in roster})!=len(roster):
        raise ValueError("invalid roster")
    def one(row):
        label,expected,target=row
        try:
            result=validate_sample(probe(target),expected)
            return {"node":label,"status":"measured",**result}
        except subprocess.TimeoutExpired:
            return {"node":label,"status":"unavailable","reason":"timeout"}
        except Exception:
            return {"node":label,"status":"unavailable","reason":"transport_or_invalid_identity"}
    with ThreadPoolExecutor(max_workers=3) as pool:
        rows=list(pool.map(one,roster))
    return {"observed_at":datetime.now(timezone.utc).isoformat(timespec="seconds"),"nodes":rows}

def render_compute(observations, required):
    data=next((x.get("data") for x in observations if x.get("action")=="compute_inventory" and x.get("status")=="ok"),None)
    if data is None:
        return "## Compute capacity\n\nConfigured compute evidence unavailable.",True
    lines=["## Linux compute capacity","Snapshot completed at "+data["observed_at"]+". Memory and GPU readings are point-in-time; CPU load is the one-minute load average, not CPU utilization."]
    partial=False
    for row in data["nodes"]:
        if row["status"]!="measured":
            lines.append(f"**{row['node']}:** unavailable ({row['reason'].replace('_',' ')}).")
            partial=True
            continue
        m=row["memory"]; g=2**30
        text=f"**{row['node']}:** {row['logical_cpus']} logical CPUs; load {row['load1']:.2f}; RAM {m['MemAvailable']/g:.1f}/{m['MemTotal']/g:.1f} GiB available; swap {(m['SwapTotal']-m['SwapFree'])/g:.1f}/{m['SwapTotal']/g:.1f} GiB used."
        for gpu in row["gpus"]:
            busy="unknown" if gpu["busy"] is None else str(gpu["busy"])+"%"
            vram="unknown" if gpu["vram_total"] is None or gpu["vram_used"] is None else f"{gpu['vram_used']/g:.2f}/{gpu['vram_total']/g:.2f} GiB"
            text+=f"\n- PCI {gpu['pci']}: VRAM {vram}; GPU busy {busy}."
        if not row["gpus"]:text+="\n- No GPU metrics exposed by this collector."
        lines.append(text)
    lines.append("Scope: configured Linux compute roster only; not every tailnet device. GPU memory may be shared. No sustained token throughput, model placement, free execution slot or admission is established by these measurements.")
    return "\n\n".join(lines),partial
