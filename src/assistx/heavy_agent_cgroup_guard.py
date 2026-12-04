"""Read-only cgroup-v2 witness for bounded background paging.

A cgroup counter is aggregate evidence, not per-process fault attribution.
An owner may explicitly select the background-swap-in policy only when all
pinned runtime cgroups have zero swap limit/residency and stable counters.
The default resource guard remains strict. No kernel controls are modified.
"""
from dataclasses import dataclass
from pathlib import Path
import os
import time

from .heavy_agent_resource_guard import ResourceHold, _kv, _stat, assess

@dataclass(frozen=True)
class Group:
    path: str
    device: int
    inode: int
    members: tuple[tuple[int,int],...]
    swap_max: int | None
    swap_current: int
    swap_in: int
    swap_out: int
    major_faults: int
    oom: int
    oom_kill: int
    psi_full_avg10: float

@dataclass(frozen=True)
class Witness:
    boot: str
    sampled_ns: int
    groups: tuple[Group,...]

def _path(proc,pid):
    rows=(proc/str(pid)/"cgroup").read_text().splitlines()
    if len(rows)!=1 or not rows[0].startswith("0::/"):
        raise ResourceHold("unified cgroup required")
    path=rows[0][3:]
    if path=="/" or any(x in ("",".","..") for x in path.split("/")[1:]):
        raise ResourceHold("unsafe or unscoped cgroup")
    return path

def collect_groups(pids,*,proc="/proc",root="/sys/fs/cgroup"):
    if (not isinstance(pids,tuple) or not 1<=len(pids)<=16
        or any(type(p) is not int or p<=0 for p in pids) or len(set(pids))!=len(pids)):
        raise ResourceHold("invalid runtime process list")
    proc=Path(proc);root=Path(root)
    try:
        start=time.monotonic_ns()
        boot=(proc/"sys/kernel/random/boot_id").read_text().strip()
        bindings={p:(_path(proc,p),_stat(proc/str(p)/"stat")[0]) for p in pids}
        groups=[]
        for path in sorted({x[0] for x in bindings.values()}):
            d=root/path.lstrip("/")
            if not d.resolve().is_relative_to(root.resolve()):
                raise ResourceHold("cgroup escaped root")
            st=d.stat()
            # Reject hierarchies: a leaf's complete member set must be pinned.
            if any(x.is_dir() for x in d.iterdir()):
                raise ResourceHold("nonleaf cgroup unsupported")
            def members():
                ids=sorted(int(x) for x in (d/"cgroup.procs").read_text().split())
                if not 1<=len(ids)<=128 or len(set(ids))!=len(ids):
                    raise ResourceHold("invalid cgroup membership")
                return tuple((p,_stat(proc/str(p)/"stat")[0]) for p in ids)
            first=members()
            if any((p,ticks) not in first for p,(g,ticks) in bindings.items() if g==path):
                raise ResourceHold("runtime not in pinned cgroup")
            limit=(d/"memory.swap.max").read_text().strip()
            stats=_kv(d/"memory.stat")
            events=_kv(d/"memory.events")
            pressure=_kv(d/"memory.pressure")
            g=Group(path,st.st_dev,st.st_ino,first,None if limit=="max" else int(limit),
                int((d/"memory.swap.current").read_text()),int(stats["pswpin"]),
                int(stats["pswpout"]),int(stats["pgmajfault"]),int(events["oom"]),
                int(events["oom_kill"]),float(dict(x.split("=") for x in pressure["full"].split())["avg10"]))
            if (any(v<0 for v in (g.swap_current,g.swap_in,g.swap_out,g.major_faults,g.oom,g.oom_kill))
                or (g.swap_max is not None and g.swap_max<0) or not 0<=g.psi_full_avg10<=100):
                raise ResourceHold("invalid cgroup counters")
            if members()!=first or (d.stat().st_dev,d.stat().st_ino)!=(st.st_dev,st.st_ino):
                raise ResourceHold("cgroup changed during sample")
            groups.append(g)
        end=time.monotonic_ns()
        if (end-start>1_000_000_000 or any((_path(proc,p),_stat(proc/str(p)/"stat")[0])!=binding
                for p,binding in bindings.items()) or (proc/"sys/kernel/random/boot_id").read_text().strip()!=boot):
            raise ResourceHold("cgroup sample identity or timing changed")
        return Witness(boot,end,tuple(groups))
    except (OSError,ValueError,KeyError,IndexError) as exc:
        raise ResourceHold("cgroup telemetry unavailable") from exc

def assess_scoped(before,after,groups_before,groups_after,*,expected_processes,
                  expected_boot,expected_device,allow_background_swap_in=False,
                  max_background_pages=64,now_ns=None):
    """Return strict assessment plus independently measured cgroup evidence.

    Optional policy admits only bounded host swap-IN, never host swap-OUT.
    No claim is made that the host pages belong to a specific other process.
    """
    now=time.monotonic_ns() if now_ns is None else now_ns
    if (type(allow_background_swap_in) is not bool or type(max_background_pages) is not int
        or not 0<=max_background_pages<=64):
        raise ResourceHold("invalid background paging policy")
    report=assess(before,after,expected_processes=expected_processes,
        expected_boot=expected_boot,expected_device=expected_device,now_ns=now)
    if (not isinstance(groups_before,Witness) or not isinstance(groups_after,Witness)
        or groups_before.boot!=expected_boot or groups_after.boot!=expected_boot
        or abs(groups_before.sampled_ns-before.monotonic_ns)>1_000_000_000
        or abs(groups_after.sampled_ns-after.monotonic_ns)>1_000_000_000
        or not 0<=now-groups_after.sampled_ns<=3_000_000_000
        or not groups_before.groups or len(groups_before.groups)!=len(groups_after.groups)):
        raise ResourceHold("cgroup sample alignment unavailable")
    identity=lambda g:(g.path,g.device,g.inode,g.members)
    if tuple(map(identity,groups_before.groups))!=tuple(map(identity,groups_after.groups)):
        raise ResourceHold("cgroup identity changed")
    members=[p for g in groups_after.groups for p in g.members]
    if len(set(members))!=len(members) or not set(expected_processes)<=set(members):
        raise ResourceHold("incomplete runtime cgroup coverage")
    scoped=[]
    for a,b in zip(groups_before.groups,groups_after.groups):
        deltas=[getattr(b,k)-getattr(a,k) for k in ("swap_in","swap_out","major_faults","oom","oom_kill")]
        if min(deltas)<0:raise ResourceHold("cgroup counters regressed")
        eligible=(a.swap_max==b.swap_max==0 and a.swap_current==b.swap_current==0
                   and all(x==0 for x in deltas) and max(a.psi_full_avg10,b.psi_full_avg10)<=1)
        scoped.append({"path":b.path,"members":len(b.members),"swap_limit_zero":a.swap_max==b.swap_max==0,
            "swap_current_bytes":b.swap_current,"swap_in_pages":deltas[0],"swap_out_pages":deltas[1],
            "major_fault_delta":deltas[2],"oom_delta":deltas[3],"oom_kill_delta":deltas[4],
            "quiet_zero_swap_group":eligible})
    blockers=list(report["blockers"])
    if not all(g["quiet_zero_swap_group"] for g in scoped):blockers.append("runtime_cgroup_not_quiet_zero_swap")
    exception=(allow_background_swap_in and blockers==["host_active_swap"]
        and report["host_swap_out_pages"]==0 and 0<report["host_swap_in_pages"]<=max_background_pages
        and all(p["major_fault_delta"]==0 for p in report["processes"]))
    if exception:blockers=[]
    return {**report,"strict_status":report["status"],"status":"hold" if blockers else "preflight_only",
            "blockers":blockers,"cgroups":scoped,"background_swap_in_exception":exception,
            "admission_granted":False}
