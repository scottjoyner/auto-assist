"""Read-only Linux witness for an owner-pinned native loopback runtime.

A witness proves observable process, mapped-file and listener identity,
not exclusive access, artifact SHA verification, or physical slot isolation.
A separate current owner authorization remains mandatory. Under restrictive
Yama policy, run the runtime as a child of its trusted supervisor so procfs
inspection remains permitted; do not weaken procfs restrictions or infer
ownership from an HTTP model alias.
"""
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import stat
import time

from .heavy_agent_resource_guard import _stat
from .lfm3_admitted_runner import AdmissionUnavailable

@dataclass(frozen=True)
class FileIdentity:
    device: int
    inode: int
    size: int
    mtime_ns: int
    ctime_ns: int

def _file_identity(st):
    if not stat.S_ISREG(st.st_mode):
        raise AdmissionUnavailable("runtime object is not a regular file")
    return FileIdentity(st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns)

@dataclass(frozen=True)
class Witness:
    boot: str
    pid: int
    start_ticks: int
    uid: int
    network_namespace: str
    executable: FileIdentity
    command_sha256: str
    model_file: FileIdentity
    port: int
    listener_inode: int

def _listener(proc,port):
    matches=[]
    # Reject competing IPv4 wildcard and IPv6 listeners for the same
    # port rather than guessing dual-stack socket semantics.
    for name in ("tcp","tcp6"):
        for line in (proc/"net"/name).read_text().splitlines()[1:]:
            fields=line.split()
            address,port_hex=fields[1].split(":")
            if fields[3]!="0A" or int(port_hex,16)!=port:
                continue
            if name!="tcp" or address!="0100007F":
                raise AdmissionUnavailable("non-loopback or ambiguous listener")
            inode=int(fields[9])
            if inode<=0:raise AdmissionUnavailable("invalid listener inode")
            matches.append(inode)
    if len(matches)!=1:
        raise AdmissionUnavailable("missing or ambiguous listener")
    return matches[0]

def _owns_socket(proc,inode):
    for fd in (proc/"fd").iterdir():
        try:
            if os.readlink(fd)==f"socket:[{inode}]":return True
        except FileNotFoundError:
            continue
    return False

def _mapped(proc,identity):
    dev=(os.major(identity.device),os.minor(identity.device))
    for line in (proc/"maps").read_text().splitlines():
        fields=line.split(None,5)
        if len(fields)<5:continue
        major,minor=(int(x,16) for x in fields[3].split(":"))
        if (major,minor)==dev and int(fields[4])==identity.inode:
            if len(fields)==6 and fields[5].endswith(" (deleted)"):
                raise AdmissionUnavailable("mapped artifact deleted")
            if "r" in fields[1]:return True
    return False

def inspect(pid,port,model_path,*,proc_root="/proc"):
    """Collect stable observations without emitting command-line contents."""
    if type(pid) is not int or pid<=0 or type(port) is not int or not 1024<=port<=65535:
        raise AdmissionUnavailable("invalid runtime identity")
    model_path=Path(model_path)
    if not model_path.is_absolute():
        raise AdmissionUnavailable("absolute model path required")
    root=Path(proc_root);p=root/str(pid)
    start=time.monotonic()
    try:
        boot=(root/"sys/kernel/random/boot_id").read_text().strip()
        ticks,_=_stat(p/"stat")
        uid=p.stat().st_uid
        ns=os.readlink(p/"ns/net")
        if ns!=os.readlink(root/"self/ns/net"):
            raise AdmissionUnavailable("runtime network namespace differs")
        executable=_file_identity((p/"exe").stat())
        raw=(p/"cmdline").read_bytes()
        if not raw or len(raw)>1024*1024:
            raise AdmissionUnavailable("runtime command identity unavailable")
        command=hashlib.sha256(raw).hexdigest()
        model=_file_identity(model_path.stat())
        if not _mapped(p,model):
            raise AdmissionUnavailable("pinned model mapping unavailable")
        listener=_listener(p,port)
        if not _owns_socket(p,listener):
            raise AdmissionUnavailable("listener not owned by runtime")
        if (time.monotonic()-start>2
            or _stat(p/"stat")[0]!=ticks or p.stat().st_uid!=uid
            or os.readlink(p/"ns/net")!=ns
            or _file_identity((p/"exe").stat())!=executable
            or hashlib.sha256((p/"cmdline").read_bytes()).hexdigest()!=command
            or _file_identity(model_path.stat())!=model
            or _listener(p,port)!=listener or not _owns_socket(p,listener)
            or (root/"sys/kernel/random/boot_id").read_text().strip()!=boot):
            raise AdmissionUnavailable("runtime identity changed during inspection")
        return Witness(boot,pid,ticks,uid,ns,executable,command,model,port,listener)
    except PermissionError as exc:
        raise AdmissionUnavailable("runtime procfs access denied by host policy") from exc
    except (OSError,ValueError,IndexError) as exc:
        raise AdmissionUnavailable("runtime custody telemetry unavailable") from exc

class OwnerAttest:
    """NativeTransport callback: authorization AND exact live witness required.

    The owner supplies independently verified artifact identity, trusted target
    and profile, and the approved original witness. This never creates grants.
    """
    def __init__(self,target,profile,native_pin,model_path,witness,authorize,*,reader=inspect):
        if not isinstance(witness,Witness) or native_pin.port!=witness.port:
            raise AdmissionUnavailable("runtime custody pin mismatch")
        self.target=target
        self.profile=profile
        self.pin=native_pin
        self.model_path=Path(model_path)
        self.witness=witness
        self.authorize=authorize
        self.reader=reader

    def __call__(self,target,profile,pin):
        if (target!=self.target or profile!=self.profile or pin!=self.pin
            or target.expires_at_ms<=int(time.time()*1000)
            or self.authorize(target,profile,pin,self.witness) is not True):
            return False
        try:
            observed=self.reader(self.witness.pid,pin.port,self.model_path)
        except AdmissionUnavailable:
            return False
        return observed==self.witness and self.authorize(target,profile,pin,self.witness) is True
