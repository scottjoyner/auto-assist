"""Read-only preflight decisions for isolated heavy-agent runtime qualification.

A plan is NOT execution permission. A runtime's architecture strings and
reported free memory are preliminary evidence, never admission.
"""
from dataclasses import dataclass

GIB = 2**30
MIB = 2**20

@dataclass(frozen=True)
class Candidate:
    name: str
    architecture: str
    weight_bytes: int
    trained_context: int

@dataclass(frozen=True)
class Runtime:
    name: str
    architecture_markers: frozenset[str]
    device_total_bytes: int
    device_free_bytes: int
    supports_parallel: bool
    supports_q8_cache: bool

@dataclass(frozen=True)
class Host:
    vram_total_bytes: int
    vram_used_bytes: int
    ram_available_bytes: int
    swap_free_bytes: int
    memory_psi_avg10: float
    active_model: bool

def plan(candidate, runtime, host, *, reserve_bytes=2*GIB):
    numbers = (candidate.weight_bytes,candidate.trained_context,
        runtime.device_total_bytes,runtime.device_free_bytes,
        host.vram_total_bytes,host.vram_used_bytes,host.ram_available_bytes,
        host.swap_free_bytes,reserve_bytes)
    if any(type(x) is not int or x < 0 for x in numbers) or not (
        0 < candidate.weight_bytes and 0 < candidate.trained_context
        and 0 < reserve_bytes < host.vram_total_bytes
        and 0 <= host.vram_used_bytes <= host.vram_total_bytes
        and 0 <= runtime.device_free_bytes <= runtime.device_total_bytes
        and 0 < runtime.device_total_bytes):
        raise ValueError("invalid capacity observation")
    if not 0 <= host.memory_psi_avg10 <= 100:
        raise ValueError("invalid memory pressure")
    free = host.vram_total_bytes-host.vram_used_bytes
    blockers=[]
    if candidate.architecture not in runtime.architecture_markers:
        blockers.append("architecture_marker_absent")
    if abs(runtime.device_total_bytes-host.vram_total_bytes)>256*MIB:
        blockers.append("device_capacity_mismatch")
    if abs(runtime.device_free_bytes-free)>1024*MIB:
        blockers.append("device_free_memory_disagreement")
    if candidate.weight_bytes+reserve_bytes>min(free,runtime.device_free_bytes):
        blockers.append("weights_and_reserve_do_not_fit")
    if host.swap_free_bytes<256*MIB:
        blockers.append("swap_headroom_low")
    if host.ram_available_bytes<8*GIB or host.memory_psi_avg10>1:
        blockers.append("host_memory_pressure")
    if host.active_model:
        blockers.append("shared_gpu_requires_owner_window")
    if not runtime.supports_parallel or not runtime.supports_q8_cache:
        blockers.append("runtime_flags_unverified")
    # Aggregate context is a launch target, never a prediction of KV fit.
    profiles=[]
    for context,slots in [(8192,1),(32768,2),(32768,4),(65536,2),
                          (65536,4),(131072,2),(262144,1),
                          (262144,2),(524288,1),(1048576,1)]:
        if context<=candidate.trained_context:
            profiles.append({"context_per_slot":context,"slots":slots,
                "aggregate_context":context*slots,"cache":"q8_0",
                "qualification":"not_measured"})
    return {"candidate":candidate.name,"runtime":runtime.name,
            "architecture_marker_present":candidate.architecture in runtime.architecture_markers,
            "status":"hold" if blockers else "preflight_only",
            "blockers":blockers,"kernel_free_vram_bytes":free,
            "runtime_free_vram_bytes":runtime.device_free_bytes,
            "profiles":profiles,"execution_authorized":False}
