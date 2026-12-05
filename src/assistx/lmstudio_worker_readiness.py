"""Read-only LM Studio native worker readiness; not an admission authority.

Never reads worker credentials, sends inference, hashes large model files,
or grants physical capacity. Configured worker identity is evidence only.
The operator must supply independently approved model-to-artifact mapping.
"""
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import time

from .bound_loop_lmstudio_transport import inventory_snapshot
from .heavy_agent_resource_guard import GIB, MIB, collect, assess


class WorkerReadinessHold(RuntimeError):
    pass


@dataclass(frozen=True)
class WorkerPin:
    provider_model: str
    artifact_basename: str
    pid: int
    start_ticks: int
    boot_id: str
    device: str


def _flag(argv, name):
    if argv.count(name)!=1:
        raise ValueError()
    i=argv.index(name)
    if i+1>=len(argv):
        raise ValueError()
    return argv[i+1]


def worker_configuration(argv, expected_basename):
    """Allowlist output fields; ignore credential flags and their values."""
    try:
        if (not isinstance(argv,(list,tuple)) or len(argv)>512
                or not argv or os.path.basename(argv[0])!="llama-server"
                or not isinstance(expected_basename,str)
                or not expected_basename.endswith(".gguf")
                or os.path.basename(expected_basename)!=expected_basename):
            raise ValueError()
        model=_flag(argv,"--model")
        if (not os.path.isabs(model) or os.path.basename(model)!=expected_basename
                or _flag(argv,"--host")!="127.0.0.1"):
            raise ValueError()
        port=int(_flag(argv,"--port"))
        context=int(_flag(argv,"--ctx-size"))
        parallel=int(_flag(argv,"--parallel"))
        if not (1<=port<=65535 and 1024<=context<=2**22 and 1<=parallel<=64):
            raise ValueError()
        return {"artifact_basename":expected_basename,"worker_port":port,
                "worker_context_argument":context,"worker_parallel_argument":parallel}
    except Exception:
        raise WorkerReadinessHold("native worker configuration unavailable") from None


def _stat_start(raw):
    return int(raw.rsplit(")",1)[1].split()[19])


def inspect_worker(pin, *, proc="/proc"):
    """Pin boot and process start across the command-line observation.

    The command line is processed only in memory. No raw argv or API key
    is returned or logged. Artifact filename is not an artifact digest.
    """
    try:
        if (not isinstance(pin,WorkerPin) or type(pin.pid) is not int or pin.pid<=0
                or type(pin.start_ticks) is not int or pin.start_ticks<=0):
            raise ValueError()
        root=Path(proc); process=root/str(pin.pid)
        boot=root/"sys/kernel/random/boot_id"
        if boot.read_text().strip()!=pin.boot_id:
            raise ValueError()
        if _stat_start((process/"stat").read_text())!=pin.start_ticks:
            raise ValueError()
        with (process/"cmdline").open("rb") as stream:
            raw=stream.read(65537)
        if not 0<len(raw)<=65536 or not raw.endswith(b"\0"):
            raise ValueError()
        argv=[os.fsdecode(x) for x in raw[:-1].split(b"\0")]
        result=worker_configuration(argv,pin.artifact_basename)
        if (_stat_start((process/"stat").read_text())!=pin.start_ticks
                or boot.read_text().strip()!=pin.boot_id):
            raise ValueError()
        return result
    except Exception:
        raise WorkerReadinessHold("native worker identity unavailable") from None


def readiness(pin, inventory_before, inventory_after, before, after, *,
              worker_before, worker_after, native_slots_status,
              native_slots_document=None, now_ns=None):
    """Project specific resource blockers and never claim physical admission."""
    try:
        model=inventory_snapshot(inventory_before,pin.provider_model)
        other=inventory_snapshot(inventory_after,pin.provider_model)
        guard=assess(before,after,expected_processes=((pin.pid,pin.start_ticks),),
                     expected_boot=pin.boot_id,expected_device=pin.device,now_ns=now_ns)
        blockers=list(guard["blockers"])
        if model!=other or worker_before!=worker_after:
            blockers.append("runtime_configuration_drift")
        if (worker_after["artifact_basename"]!=pin.artifact_basename
                or worker_after["worker_parallel_argument"]!=model.configured_parallel):
            blockers.append("worker_configuration_mismatch")
        # Context arguments and the inventory's rounded context can differ.
        # Do not treat either as a measured per-slot capacity.
        if abs(worker_after["worker_context_argument"]-model.configured_context)>256:
            blockers.append("worker_context_configuration_mismatch")
        if native_slots_status in (401,403):
            blockers.append("native_slot_authority_unavailable")
        elif (native_slots_status!=200 or not isinstance(native_slots_document,list)
                or not native_slots_document or len(native_slots_document)>64
                or any(not isinstance(row,dict) for row in native_slots_document)):
            blockers.append("native_slot_observation_unavailable")
        # Even genuine /slots is a snapshot, not a fenced, independently
        # owner-attested terminal. Always preserve this unresolved condition.
        blockers.append("independent_physical_custody_unverified")
        return {"status":"hold","admission_granted":False,
                "provider_model":pin.provider_model,"configured_context":model.configured_context,
                "configured_parallel":model.configured_parallel,
                "loaded_instances":model.loaded_instances,
                "worker":worker_after,"blockers":sorted(set(blockers)),
                "resource_observation":guard,"physical_slots_verified":False,
                "artifact_digest_verified":False,"per_slot_context_verified":False}
    except Exception:
        raise WorkerReadinessHold("readiness observation unavailable") from None
