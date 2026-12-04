"""Bounded resource sampling around an explicitly authorized synthetic canary.

Never cancel or retry an ambiguous inference. Failed telemetry or resource
checks invalidate the qualification, even if the model returns correct data.
This is observational evidence, not continuous enforcement or admission.
"""
from threading import Event, Thread, Lock
import time

from .heavy_agent_cgroup_guard import assess_scoped
from .heavy_agent_resource_guard import ResourceHold

def run_monitored(run, sample, *, allow_background_swap_in=False, interval=2,
                  max_samples=180,pass_guard=False):
    if (type(interval) is not int or not 1<=interval<=5
        or type(max_samples) is not int or not 3<=max_samples<=600
        or type(allow_background_swap_in) is not bool or type(pass_guard) is not bool):
        raise ResourceHold("invalid monitor bounds")
    a,ga=sample()
    time.sleep(interval)
    b,gb=sample()
    pin=dict(expected_processes=tuple((p.pid,p.start_ticks) for p in a.processes),
             expected_boot=a.boot,expected_device=a.device,
             allow_background_swap_in=allow_background_swap_in)
    def check(a,b,ga,gb):
        return assess_scoped(a,b,ga,gb,**pin)
    preflight=check(a,b,ga,gb)
    if preflight["status"]!="preflight_only":
        return {"status":"hold","reason":"resource_preflight","preflight":preflight,
                "dispatched":False,"functional_pass":False,"resource_pass":False,
                "admission_granted":False}
    checks=[preflight]
    errors=[]
    stop=Event()
    lock=Lock()
    def sample_window():
        nonlocal b,gb
        if len(checks)>=max_samples:raise ResourceHold("resource sample budget exhausted")
        c,gc=sample()
        checks.append(check(b,c,gb,gc))
        b,gb=c,gc
    def monitor():
        nonlocal a,b,ga,gb
        try:
            while not stop.wait(interval):
                with lock:
                    if time.monotonic_ns()-b.monotonic_ns>=1_000_000_000:
                        sample_window()
        except Exception:
            errors.append("resource_monitor_unavailable")
    def gate():
        with lock:
            if errors or any(r["blockers"] for r in checks):
                return False
            try:
                # Refresh before every later wave; a failed window is sticky.
                delay=1.01-(time.monotonic_ns()-b.monotonic_ns)/1e9
                if delay>0:time.sleep(delay)
                sample_window()
                return not checks[-1]["blockers"]
            except Exception:
                errors.append("resource_wave_gate_unavailable")
                return False
    thread=Thread(target=monitor,daemon=True)
    thread.start()
    result=None
    try:
        result=run(gate) if pass_guard else run()
    except Exception:
        errors.append("canary_execution_unresolved")
    finally:
        stop.set()
        thread.join()
    # Last full interval also covers a very short invocation. It does not
    # cancel in-flight work, and a failure here never triggers another call.
    try:
        if len(checks)>=max_samples:raise ResourceHold("sample budget exhausted")
        time.sleep(interval)
        c,gc=sample()
        checks.append(check(b,c,gb,gc))
    except Exception:
        errors.append("resource_postflight_unavailable")
    blockers=sorted({v for r in checks for v in r["blockers"]})
    clean=not errors and not blockers
    functional=(isinstance(result,dict) and result.get("status")=="verified_canary"
                and result.get("admission_granted") is False)
    success=clean and functional
    return {"status":"verified_canary" if success else "hold",
            "dispatched":True,"functional_pass":functional,"resource_pass":clean,
            "resource_policy":{"allow_background_swap_in":allow_background_swap_in,"interval_seconds":interval},
            "resource_windows":len(checks),
            "resource_blockers":blockers,"errors":errors,
            "host_swap_in_pages":sum(r["host_swap_in_pages"] for r in checks),
            "host_swap_out_pages":sum(r["host_swap_out_pages"] for r in checks),
            "background_exception_windows":sum(r["background_swap_in_exception"] for r in checks),
            "resource_checks":checks,"result":result,"admission_granted":False}
