"""Read-only recovery candidates for swapped inference services.

Never issue restart, kill, swapoff or set-property from this module.
A quiet HTTP snapshot is not proof of drained work or exclusive ownership.
The owner must fence dispatch and verify a rollback configuration before
any maintenance operation.
"""
from dataclasses import dataclass
import re

KIB=1024
GIB=1024**3

class RecoveryHold(ValueError):pass

@dataclass(frozen=True)
class Runtime:
    pid:int
    start_ticks:int
    port:int
    alias:str
    cgroup:str
    swap_bytes:int
    group_swap_bytes:int
    group_memory_bytes:int
    group_swap_max:str
    main_pid:int|None
    group_members:tuple[int,...]
    idle:bool|None

def plan(node,available_bytes,runtimes,*,ram_floor=2*GIB):
    if (not isinstance(node,str) or not node or type(available_bytes) is not int
        or available_bytes<0 or type(ram_floor) is not int or ram_floor<GIB):
        raise RecoveryHold("invalid memory policy")
    rows=tuple(runtimes)
    if not 1<=len(rows)<=64 or len({r.pid for r in rows})!=len(rows):
        raise RecoveryHold("invalid runtime inventory")
    candidates=[]
    for r in rows:
        if (not isinstance(r,Runtime) or type(r.pid) is not int or r.pid<1
            or type(r.start_ticks) is not int or r.start_ticks<1
            or type(r.port) is not int or not 1<=r.port<=65535
            or not isinstance(r.cgroup,str) or not r.cgroup.startswith("/")
            or any(type(v) is not int or v<0 for v in
                   (r.swap_bytes,r.group_swap_bytes,r.group_memory_bytes))
            or not isinstance(r.group_members,tuple)
            or any(type(p) is not int or p<1 for p in r.group_members)
            or len(set(r.group_members))!=len(r.group_members)
            or r.group_swap_max!="max" and not re.fullmatch(r"[0-9]+",r.group_swap_max)
            or r.idle is not None and type(r.idle) is not bool):
            raise RecoveryHold("invalid runtime observation")
        leaf=r.cgroup.rsplit("/",1)[-1]
        dedicated=(leaf.endswith(".service") and r.main_pid==r.pid
                   and r.group_members==(r.pid,))
        # Conservative double-reservation: no reliance on freeing the
        # running process's current memory before a replacement starts.
        # Not a measured reload peak or authorization to restart.
        estimated_floor=ram_floor+r.group_memory_bytes+r.group_swap_bytes
        blockers=[]
        if not dedicated:blockers.append("exclusive_service_custody_unverified")
        if r.idle is not True:blockers.append("endpoint_idle_unverified")
        if available_bytes<estimated_floor:blockers.append("conservative_restart_headroom_insufficient")
        if r.group_swap_bytes==0 and r.swap_bytes==0:
            action="no_residency_recovery_needed"
        elif blockers:
            action="hold_for_reconciliation"
        else:
            action="owner_review_rolling_restart_candidate"
        candidates.append({"pid":r.pid,"start_ticks":r.start_ticks,"port":r.port,
            "alias":r.alias,"service":leaf,"process_swap_bytes":r.swap_bytes,
            "group_swap_bytes":r.group_swap_bytes,"swap_limit":r.group_swap_max,
            "dedicated_single_process":dedicated,"endpoint_idle_observed":r.idle,
            "conservative_restart_floor_bytes":estimated_floor,
            "action":action,"blockers":blockers,
            "required_before_mutation":["fence_all_dispatch","verify_exact_runtime_and_service",
                "confirm_reload_peak_and_rollback","owner_authorize_maintenance"],
            "mutation_authorized":False})
    return {"node":node,"available_bytes":available_bytes,
            "observed_process_swap_bytes":sum(r.swap_bytes for r in rows),
            "runtimes":sorted(candidates,key=lambda c:-c["process_swap_bytes"]),
            "admission_granted":False,"mutation_authorized":False}
