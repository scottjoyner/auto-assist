"""Read-only host memory admission for the heavy inference lane.

Installer must supply the authoritative runtime PID/start-time inventory and
measured profile requirements. This check never grants a slot, drains swap,
changes sysctls, stops services, or equates free RAM with zero inference swap.
"""
from dataclasses import dataclass
from pathlib import Path

@dataclass(frozen=True)
class RuntimeProcess:
    pid: int
    start_ticks: int


def _numbers(path, keys):
    result={}
    for line in path.read_text().splitlines():
        key,sep,raw=line.partition(':')
        if sep and key in keys:
            fields=raw.split()
            if len(fields)!=2 or fields[1]!='kB' or not fields[0].isdigit() or key in result:
                raise ValueError('invalid memory counter')
            result[key]=int(fields[0])
    if set(result)!=set(keys):raise ValueError('missing memory counters')
    return result


def _start_ticks(path):
    # /proc/PID/stat comm can contain spaces and closing parentheses.
    return int(path.read_text().rsplit(')',1)[1].split()[19])


def evaluate_memory_admission(processes,*,min_available_kib,min_swap_free_kib,proc_root='/proc'):
    """Fail closed on incomplete identity/counter evidence; no side effects."""
    root=Path(proc_root);reasons=[];processes=tuple(processes);used=0
    if (type(min_available_kib) is not int or min_available_kib<=0 or
        type(min_swap_free_kib) is not int or min_swap_free_kib<0 or
        not processes or any(not isinstance(p,RuntimeProcess) or type(p.pid) is not int or p.pid<=0 or type(p.start_ticks) is not int or p.start_ticks<=0 for p in processes) or
        len({p.pid for p in processes})!=len(processes)):
        raise ValueError('invalid owner memory policy')
    try:
        host=_numbers(root/'meminfo',('MemAvailable','SwapTotal','SwapFree'))
        if host['SwapFree']>host['SwapTotal']:raise ValueError('invalid swap counters')
        for p in processes:
            directory=root/str(p.pid)
            if _start_ticks(directory/'stat')!=p.start_ticks:raise ValueError('runtime identity changed')
            used+=_numbers(directory/'status',('VmSwap',))['VmSwap']
            if _start_ticks(directory/'stat')!=p.start_ticks:raise ValueError('runtime identity changed')
    except (OSError,ValueError,IndexError):
        return {'status':'hold','reasons':['memory_evidence_unavailable']}
    if host['MemAvailable']<min_available_kib:reasons.append('available_ram_low')
    # Hosts without swap do not need artificial swap capacity.
    if host['SwapTotal'] and host['SwapFree']<min_swap_free_kib:reasons.append('swap_reserve_low')
    if used:reasons.append('inference_process_swap_present')
    return {'status':'hold' if reasons else 'pass','reasons':reasons,'available_kib':host['MemAvailable'],
            'swap_free_kib':host['SwapFree'],'inference_swap_kib':used,'process_count':len(processes)}


def evaluate_cgroup_swap_controls(processes,*,proc_root='/proc',cgroup_root='/sys/fs/cgroup'):
    """Require both zero effective swap limit and zero residual cgroup swap.

    A newly lowered memory.swap.max does not reclaim existing swapped pages.
    Deduplicate shared cgroups; never follow a caller-supplied cgroup path.
    """
    processes=tuple(processes);root=Path(proc_root);cgroot=Path(cgroup_root);seen=set();used=0;reasons=[]
    if not processes or any(not isinstance(p,RuntimeProcess) or type(p.pid) is not int or p.pid<=0 or type(p.start_ticks) is not int or p.start_ticks<=0 for p in processes):raise ValueError('invalid owner process inventory')
    try:
        for p in processes:
            directory=root/str(p.pid)
            if _start_ticks(directory/'stat')!=p.start_ticks:raise ValueError('identity changed')
            lines=[s[3:] for s in (directory/'cgroup').read_text().splitlines() if s.startswith('0::')]
            if len(lines)!=1 or not lines[0].startswith('/') or '..' in Path(lines[0]).parts:raise ValueError('invalid cgroup evidence')
            path=cgroot/lines[0].lstrip('/')
            if path not in seen:
                limit=(path/'memory.swap.max').read_text().strip();current=(path/'memory.swap.current').read_text().strip()
                if not current.isdigit() or (limit!='max' and not limit.isdigit()):raise ValueError('invalid swap control')
                if limit!='0' and 'swap_limit_not_zero' not in reasons:reasons.append('swap_limit_not_zero')
                used+=int(current);seen.add(path)
            if _start_ticks(directory/'stat')!=p.start_ticks or [s[3:] for s in (directory/'cgroup').read_text().splitlines() if s.startswith('0::')]!=lines:raise ValueError('identity changed')
    except (OSError,ValueError,IndexError):return {'status':'hold','reasons':['cgroup_swap_evidence_unavailable']}
    if used:reasons.append('residual_cgroup_swap_present')
    return {'status':'hold' if reasons else 'pass','reasons':reasons,'cgroup_swap_bytes':used,'cgroups':len(seen)}
