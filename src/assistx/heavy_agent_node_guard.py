"""Read-only node memory gate for low-capacity inference lanes.

Owner-configured process inventory is required for qualification; observing
named processes does not establish that every inference process is covered.
This gate provides preflight evidence, not a slot lease or admission.
"""
from dataclasses import dataclass
import re
import time

class NodeHold(ValueError):pass

@dataclass(frozen=True)
class Process:
    pid:int
    start_ticks:int
    swap_kib:int

@dataclass(frozen=True)
class Sample:
    boot:str
    observed_ns:int
    mem_available_kib:int
    swap_free_kib:int
    psi_full:float
    swap_in:int
    swap_out:int
    processes:tuple[Process,...]

def parse(raw,*,observed_ns):
    """Parse the fixed probe format, rejecting missing/duplicate fields."""
    if not isinstance(raw,str) or len(raw)>65536:raise NodeHold("sample size")
    fields={};processes=[]
    for line in raw.splitlines():
        a=line.split()
        if len(a)==4 and a[0]=="process":
            if any(not re.fullmatch(r"[0-9]{1,20}",x) for x in a[1:]):
                raise NodeHold("bad process")
            processes.append(Process(*map(int,a[1:])))
        elif len(a)==2 and a[0] not in fields:
            fields[a[0]]=a[1]
        else:raise NodeHold("bad field")
    if set(fields)!={"boot","available","swap_free","psi_full","swap_in","swap_out"}:
        raise NodeHold("incomplete sample")
    if not re.fullmatch(r"[0-9a-f-]{36}",fields["boot"]):raise NodeHold("bad boot")
    if any(not re.fullmatch(r"[0-9]{1,20}",fields[k]) for k in ("available","swap_free","swap_in","swap_out")):
        raise NodeHold("bad counter")
    if not re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,6})?",fields["psi_full"]):raise NodeHold("bad pressure")
    psi=float(fields["psi_full"])
    if not 0<=psi<=100 or not 1<=len(processes)<=64 or len({p.pid for p in processes})!=len(processes):
        raise NodeHold("invalid process coverage")
    if any(p.pid<1 or p.start_ticks<1 for p in processes):raise NodeHold("invalid process identity")
    return Sample(fields["boot"],observed_ns,int(fields["available"]),int(fields["swap_free"]),psi,
                  int(fields["swap_in"]),int(fields["swap_out"]),tuple(sorted(processes,key=lambda p:p.pid)))

def assess(before,after,*,expected=None,ram_floor_kib=2*1024**2,swap_floor_kib=256*1024,now_ns=None):
    if any(type(v) is not int or v<=0 for v in (ram_floor_kib,swap_floor_kib)):
        raise NodeHold("invalid resource policy")
    now=time.monotonic_ns() if now_ns is None else now_ns
    blockers=[]
    a,b=before,after
    ids=lambda s:tuple((p.pid,p.start_ticks) for p in s.processes)
    if not 1_000_000_000<=b.observed_ns-a.observed_ns<=30_000_000_000 or not 0<=now-b.observed_ns<=5_000_000_000:
        blockers.append("sample_window_invalid")
    if a.boot!=b.boot or ids(a)!=ids(b):blockers.append("runtime_identity_changed")
    if expected is None or ids(b)!=tuple(expected):blockers.append("owner_process_inventory_unverified")
    if min(a.mem_available_kib,b.mem_available_kib)<ram_floor_kib:blockers.append("available_ram_below_floor")
    if min(a.swap_free_kib,b.swap_free_kib)<swap_floor_kib:blockers.append("swap_headroom_below_floor")
    if max(a.psi_full,b.psi_full)>1:blockers.append("memory_pressure")
    if any(p.swap_kib for s in (a,b) for p in s.processes):blockers.append("inference_swap_resident")
    di=b.swap_in-a.swap_in;do=b.swap_out-a.swap_out
    if min(di,do)<0:blockers.append("counter_reset")
    elif di or do:blockers.append("host_active_swap")
    return {"status":"preflight_only" if not blockers else "hold","blockers":blockers,
            "available_ram_kib":b.mem_available_kib,"swap_free_kib":b.swap_free_kib,
            "inference_swap_kib":sum(p.swap_kib for p in b.processes),
            "process_count":len(b.processes),"swap_in_delta":di,"swap_out_delta":do,
            "psi_full_avg10":b.psi_full,"admission_granted":False}
