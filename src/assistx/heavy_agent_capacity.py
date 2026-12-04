"""Offline planning for qualified heavy-agent profiles.

Never grants a lease or invokes a runtime. All capacity values must come
from trusted, exact-profile acceptance measurements, not model declarations.
"""
from dataclasses import dataclass
from math import isfinite

@dataclass(frozen=True)
class Profile:
    profile_id: str
    model: str
    trained_context: int
    measured_context_per_slot: int
    measured_slots: int
    measured_peak_vram_bytes: int
    task_passes: int
    task_total: int
    successful_tasks_per_minute: float
    p95_seconds: float
    full_gpu: bool
    context_verified: bool
    tool_contract_verified: bool
    reasoning_mode: str = 'strict'

def select_profiles(profiles, *, prompt_tokens, output_tokens, parallel_jobs,
                    vram_bytes, reserve_bytes, min_pass_rate=0.95):
    """Rank exact configurations; never infer capacity by dividing free VRAM."""
    for value in (prompt_tokens, output_tokens, parallel_jobs, vram_bytes, reserve_bytes):
        if type(value) is not int or value <= 0:
            raise ValueError("invalid capacity request")
    if reserve_bytes >= vram_bytes or not 0 < min_pass_rate <= 1:
        raise ValueError("invalid budget")
    if len({p.profile_id for p in profiles}) != len(profiles):
        raise ValueError("ambiguous profile identity")
    eligible = []
    for p in profiles:
        ints = (p.trained_context,p.measured_context_per_slot,p.measured_slots,
                p.measured_peak_vram_bytes,p.task_passes,p.task_total)
        if any(type(v) is not int or v <= 0 for v in ints):
            continue
        if p.reasoning_mode not in {"strict","isolated"}:
            continue
        if not (p.full_gpu is True and p.context_verified is True and p.tool_contract_verified is True):
            continue
        if not (p.task_passes <= p.task_total and p.task_passes/p.task_total >= min_pass_rate):
            continue
        if not (isfinite(p.successful_tasks_per_minute) and p.successful_tasks_per_minute > 0
                and isfinite(p.p95_seconds) and p.p95_seconds > 0):
            continue
        if (p.measured_slots < parallel_jobs or
            not prompt_tokens + output_tokens <= p.measured_context_per_slot <= p.trained_context or
            p.measured_peak_vram_bytes > vram_bytes - reserve_bytes):
            continue
        eligible.append(p)
    return sorted(eligible, key=lambda p: (-p.successful_tasks_per_minute,
        p.p95_seconds, -p.task_passes/p.task_total, -p.measured_context_per_slot, p.profile_id))
