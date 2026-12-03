"""Owner-pinned, non-mutating maintenance capsule for a dedicated runtime.

The capsule binds an exact systemd configuration and invocation to a
proposed zero-swap drop-in. Existing swap is not reclaimed by this policy.
A maintenance owner must independently drain *all* clients, measure the
reload peak, apply the drop-in and validate the replacement process.
"""
from dataclasses import asdict,dataclass
import hashlib
import json
import re
import time

GIB=2**30
DROPIN_NAME="90-assistx-inference-noswap.conf"
DROPIN=b"[Service]\nMemoryAccounting=yes\nMemorySwapMax=0\n"
_HEX32=re.compile(r"[0-9a-f]{32}")
_SHA=re.compile(r"[0-9a-f]{64}")
_UNIT=re.compile(r"[A-Za-z0-9_.@-]{1,128}\.service")

class MaintenanceHold(ValueError):pass

def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(",",":"),
        allow_nan=False).encode()).hexdigest()

@dataclass(frozen=True)
class Snapshot:
    node:str
    boot:str
    unit:str
    invocation:str
    pid:int
    start_ticks:int
    fragment_sha256:str
    dropins:tuple[tuple[str,str],...]
    swap_max:str
    group_swap_bytes:int
    process_swap_bytes:int
    available_bytes:int
    group_members:tuple[int,...]
    idle:bool
    need_reload:bool
    observed_at_ms:int
    config_group_or_world_writable:bool=False

    def __post_init__(self):
        if (not isinstance(self.node,str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}",self.node)
            or not isinstance(self.boot,str) or not re.fullmatch(r"[0-9a-f-]{36}",self.boot)
            or not isinstance(self.unit,str) or not _UNIT.fullmatch(self.unit)
            or not isinstance(self.invocation,str) or not _HEX32.fullmatch(self.invocation)
            or not isinstance(self.fragment_sha256,str) or not _SHA.fullmatch(self.fragment_sha256)
            or any(type(v) is not int or v<1 for v in (self.pid,self.start_ticks,self.observed_at_ms))
            or any(type(v) is not int or v<0 for v in (self.group_swap_bytes,self.process_swap_bytes,self.available_bytes))
            or not isinstance(self.swap_max,str) or not re.fullmatch(r"max|[0-9]{1,20}",self.swap_max)
            or not isinstance(self.group_members,tuple)
            or any(type(v) is not int or v<1 for v in self.group_members)
            or len(set(self.group_members))!=len(self.group_members)
            or type(self.idle) is not bool or type(self.need_reload) is not bool
            or type(self.config_group_or_world_writable) is not bool
            or not isinstance(self.dropins,tuple)
            or any(not isinstance(p,tuple) or len(p)!=2 or not isinstance(p[0],str)
                or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}\.conf",p[0])
                or not isinstance(p[1],str) or not _SHA.fullmatch(p[1]) for p in self.dropins)
            or len(dict(self.dropins))!=len(self.dropins)):
            raise MaintenanceHold("invalid snapshot")
    @property
    def identity(self):
        return digest({k:v for k,v in asdict(self).items() if k not in
             ("available_bytes","process_swap_bytes","group_swap_bytes","idle","observed_at_ms")})

def prepare(snapshot,*,reload_peak_bytes=None,now_ms=None):
    now=int(time.time()*1000) if now_ms is None else now_ms
    if not isinstance(snapshot,Snapshot) or not 0<=now-snapshot.observed_at_ms<=30000:
        raise MaintenanceHold("fresh service snapshot required")
    s=snapshot
    blockers=[]
    if s.group_members!=(s.pid,):blockers.append("service_not_dedicated")
    if not s.idle:blockers.append("service_not_idle")
    if s.need_reload:blockers.append("manager_configuration_stale")
    if s.config_group_or_world_writable:blockers.append("unit_configuration_writable_by_others")
    if DROPIN_NAME in dict(s.dropins):blockers.append("dropin_already_exists")
    if type(reload_peak_bytes) is not int or reload_peak_bytes<=0:
        blockers.append("measured_reload_peak_missing")
    elif s.available_bytes<2*GIB+reload_peak_bytes:
        blockers.append("reload_headroom_insufficient")
    # The exact original config is pinned, not copied into telemetry.
    return {"schema":"heavy-maintenance-capsule.v1","node":s.node,"unit":s.unit,
            "snapshot_identity":s.identity,"original_fragment_sha256":s.fragment_sha256,
            "original_dropins":[list(p) for p in s.dropins],"original_swap_max":s.swap_max,
            "dropin_name":DROPIN_NAME,"dropin_sha256":hashlib.sha256(DROPIN).hexdigest(),
            "dropin_text":DROPIN.decode(),"rollback":"remove_only_exact_owned_dropin_then_reload_and_restore_service",
            "blockers":blockers+["all_client_dispatch_drain_unverified","maintenance_authorization_unverified"],
            "mutation_authorized":False,"admission_granted":False}

def validate_replacement(original,current,*,expected_dropin_sha256,now_ms=None):
    """Verify restored endpoint after an external controlled restart.

    Configuration evidence does not prove inference correctness or ongoing
    zero-swap residency. A resource window and functional canary follow.
    """
    now=int(time.time()*1000) if now_ms is None else now_ms
    if not isinstance(original,Snapshot) or not isinstance(current,Snapshot):
        raise MaintenanceHold("snapshots required")
    if expected_dropin_sha256!=hashlib.sha256(DROPIN).hexdigest():
        raise MaintenanceHold("unknown dropin")
    if DROPIN_NAME in dict(original.dropins):raise MaintenanceHold("original dropin collision")
    expected=dict(original.dropins);expected[DROPIN_NAME]=expected_dropin_sha256
    checks={
        "fresh":0<=now-current.observed_at_ms<=30000 and current.observed_at_ms>original.observed_at_ms,
        "same_service":(original.node,original.boot,original.unit)==(current.node,current.boot,current.unit),
        "new_invocation":original.invocation!=current.invocation and
             (original.pid,original.start_ticks)!=(current.pid,current.start_ticks),
        "fragment_unchanged":original.fragment_sha256==current.fragment_sha256,
        "dropins_exact":dict(current.dropins)==expected,
        "dedicated":current.group_members==(current.pid,),
        "no_swap":current.swap_max=="0" and current.group_swap_bytes==0 and current.process_swap_bytes==0,
        "idle_and_current":current.idle and not current.need_reload,
        "configuration_permissions":not current.config_group_or_world_writable,
        "ram_floor":current.available_bytes>=2*GIB,
    }
    return {"status":"configuration_restored" if all(checks.values()) else "hold",
            "checks":checks,"resource_window_verified":False,
            "functional_canary_verified":False,"admission_granted":False}
