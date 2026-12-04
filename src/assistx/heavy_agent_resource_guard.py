"""Read-only Linux resource preflight for already loaded inference runtimes.

A point-in-time sample cannot prove future memory residency. Pin the boot,
process start ticks and PCI device; compare counter deltas without attributing
host-wide paging or file-backed major faults to a particular process.
"""
from dataclasses import dataclass
from pathlib import Path
import os
import re
import time

GIB=2**30
MIB=2**20

class ResourceHold(RuntimeError):
    pass

@dataclass(frozen=True)
class Process:
    pid: int
    start_ticks: int
    swap_bytes: int
    major_faults: int

@dataclass(frozen=True)
class Sample:
    boot: str
    device: str
    monotonic_ns: int
    available_bytes: int
    swap_total_bytes: int
    swap_free_bytes: int
    vram_total_bytes: int
    vram_used_bytes: int
    psi_full_avg10: float
    swap_in_pages: int
    swap_out_pages: int
    processes: tuple[Process,...]

def _kv(path,sep=None):
    rows={}
    for line in path.read_text().splitlines():
        fields=line.split(sep,1) if sep else line.split(None,1)
        if len(fields)==2:rows[fields[0]]=fields[1].strip()
    return rows

def _kb(fields,key):
    parts=fields[key].split()
    if len(parts)!=2 or parts[1]!="kB":raise ValueError("invalid unit")
    value=int(parts[0])
    if value<0:raise ValueError("negative memory")
    return value*1024

def _stat(path):
    raw=path.read_text()
    # comm may contain spaces and parentheses; last close delimiter is correct.
    fields=raw.rsplit(")",1)[1].split()
    return int(fields[19]),int(fields[9])

def collect(pids,device,*,proc="/proc",pci="/sys/bus/pci/devices"):
    if (not isinstance(device,str) or not re.fullmatch(r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]",device)
        or not isinstance(pids,tuple) or not 1<=len(pids)<=16
        or any(type(p) is not int or p<=0 for p in pids) or len(set(pids))!=len(pids)):
        raise ResourceHold("invalid resource identity")
    proc=Path(proc);gpu=Path(pci)/device
    try:
        boot=(proc/"sys/kernel/random/boot_id").read_text().strip()
        if not re.fullmatch(r"[0-9a-f-]{36}",boot):raise ValueError("invalid boot")
        start=time.monotonic_ns()
        mem=_kv(proc/"meminfo",":")
        vm=_kv(proc/"vmstat")
        pressure=_kv(proc/"pressure/memory")
        psi=float(dict(x.split("=") for x in pressure["full"].split())["avg10"])
        total=int((gpu/"mem_info_vram_total").read_text())
        used=int((gpu/"mem_info_vram_used").read_text())
        rows=[]
        for pid in sorted(pids):
            path=proc/str(pid)
            ticks,_=_stat(path/"stat")
            status=_kv(path/"status",":")
            swap=_kb(status,"VmSwap")
            end_ticks,major=_stat(path/"stat")
            if end_ticks!=ticks:raise ResourceHold("process identity changed during sample")
            rows.append(Process(pid,ticks,swap,major))
        end=time.monotonic_ns()
        if end-start>1_000_000_000:raise ResourceHold("resource sample too slow")
        if boot!=(proc/"sys/kernel/random/boot_id").read_text().strip():
            raise ResourceHold("boot changed during sample")
        sample=Sample(boot,device,end,_kb(mem,"MemAvailable"),_kb(mem,"SwapTotal"),
            _kb(mem,"SwapFree"),total,used,psi,int(vm["pswpin"]),int(vm["pswpout"]),tuple(rows))
        if (not 0<=sample.swap_free_bytes<=sample.swap_total_bytes
            or not 0<=used<=total or total<=0 or not 0<=psi<=100
            or min(sample.swap_in_pages,sample.swap_out_pages)<0
            or any(r.start_ticks<=0 or r.major_faults<0 for r in rows)):
            raise ValueError("invalid resource sample")
        return sample
    except (OSError,ValueError,KeyError,IndexError) as exc:
        raise ResourceHold("resource telemetry unavailable") from exc

def assess(before,after,*,expected_processes,expected_boot,expected_device,now_ns=None,
           ram_floor=8*GIB,vram_reserve=2*GIB,swap_reserve=256*MIB):
    """Conservative zero-residency/zero-host-paging policy for new dispatches."""
    now=time.monotonic_ns() if now_ns is None else now_ns
    if (any(type(x) is not int or x<0 for x in (ram_floor,vram_reserve,swap_reserve,now))
        or not isinstance(before,Sample) or not isinstance(after,Sample)):
        raise ResourceHold("invalid resource policy")
    interval=(after.monotonic_ns-before.monotonic_ns)/1e9
    if not 1<=interval<=30 or not 0<=now-after.monotonic_ns<=3_000_000_000:
        raise ResourceHold("stale or invalid sample window")
    for s in (before,after):
        if (s.boot!=expected_boot or s.device!=expected_device
            or tuple((p.pid,p.start_ticks) for p in s.processes)!=expected_processes
            or not s.processes):
            raise ResourceHold("resource identity mismatch")
    ins=after.swap_in_pages-before.swap_in_pages
    outs=after.swap_out_pages-before.swap_out_pages
    faults=[b.major_faults-a.major_faults for a,b in zip(before.processes,after.processes)]
    if min(ins,outs,*faults)<0:raise ResourceHold("resource counters regressed")
    blockers=[]
    if min(before.available_bytes,after.available_bytes)<ram_floor: blockers.append("ram_headroom_low")
    if min(s.vram_total_bytes-s.vram_used_bytes for s in (before,after))<vram_reserve: blockers.append("vram_headroom_low")
    if any(s.swap_total_bytes and s.swap_free_bytes<swap_reserve for s in (before,after)): blockers.append("swap_headroom_low")
    if max(before.psi_full_avg10,after.psi_full_avg10)>1: blockers.append("memory_pressure")
    if any(p.swap_bytes for s in (before,after) for p in s.processes): blockers.append("runtime_swap_resident")
    if ins or outs: blockers.append("host_active_swap")
    return {"status":"hold" if blockers else "preflight_only","blockers":blockers,
        "interval_seconds":interval,"host_swap_in_pages":ins,"host_swap_out_pages":outs,
        "processes":[{"pid":p.pid,"swap_bytes":p.swap_bytes,"major_fault_delta":f}
                     for p,f in zip(after.processes,faults)],"admission_granted":False}

class ResourceGuard:
    """Caller owns the exact boot/process/device binding and fresh sample cache."""
    def __init__(self, samples, *, boot, device, processes, **policy):
        self.samples=samples
        self.boot=boot
        self.device=device
        self.processes=processes
        self.policy=policy

    def __call__(self,target,profile):
        before,after=self.samples(target,profile)
        r=assess(before,after,expected_processes=self.processes,
                 expected_boot=self.boot,expected_device=self.device,**self.policy)
        if r["status"]!="preflight_only":
            raise ResourceHold(",".join(r["blockers"]))
        return True
