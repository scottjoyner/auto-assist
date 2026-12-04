"""Read-only R9700 service resource-policy inspection.

Systemd unit configuration, an active service's effective cgroup controls,
and unrelated services' resource policies are deliberately reported as
separate evidence. This module never starts, stops, or authorizes workloads.
"""
from __future__ import annotations

from pathlib import Path, PurePosixPath

GIB = 1024**3
BONSAI_SERVICE_POLICY = {
    "MemoryAccounting": "yes",
    "MemoryHigh": 14 * GIB,
    "MemoryMax": 16 * GIB,
    "MemorySwapMax": 0,
}


def parse_systemd_properties(output: str) -> dict[str, str]:
    """Parse the restricted ``systemctl show -p`` key/value representation."""
    if not isinstance(output, str):
        raise ValueError("systemd properties must be text")
    result: dict[str, str] = {}
    for line in output.splitlines():
        if not line:
            continue
        key, sep, value = line.partition("=")
        if not sep or not key or key in result:
            raise ValueError("malformed or duplicate systemd property")
        result[key] = value
    return result


def _uint(value: object) -> int:
    if not isinstance(value, str) or not value.isascii() or not value.isdecimal():
        raise ValueError("systemd resource limit is not a finite integer")
    return int(value)


def _cgroup_file(root: Path, control_group: str, name: str) -> Path:
    rel = PurePosixPath(control_group)
    if (not control_group.startswith("/") or ".." in rel.parts
            or any(part in ("", ".") for part in rel.parts[1:])):
        raise ValueError("unsafe systemd control-group path")
    base = root.resolve(strict=True)
    target = base.joinpath(*rel.parts[1:])
    resolved = target.resolve(strict=True)
    if resolved != base and base not in resolved.parents:
        raise ValueError("control-group path escapes cgroup root")
    return resolved / name


def inspect_bonsai_service_policy(
    properties: dict[str, str], *, cgroup_root: Path = Path("/sys/fs/cgroup")
) -> dict:
    """Verify configured policy and, when active, the effective cgroup.

    An inactive unit has no effective cgroup. Its configured policy can be
    validated, but the result explicitly reports effective state as
    ``NOT_ACTIVE`` rather than claiming a live cgroup has been inspected.
    """
    reasons: list[str] = []
    configured: dict[str, object] = {}
    effective: dict[str, object] = {"status": "NOT_ACTIVE", "values": None}

    if properties.get("LoadState") != "loaded":
        reasons.append("BONSAI_UNIT_NOT_LOADED")
    for key, expected in BONSAI_SERVICE_POLICY.items():
        raw = properties.get(key)
        try:
            actual: object = raw if key == "MemoryAccounting" else _uint(raw)
        except ValueError:
            actual = None
        configured[key] = actual
        if actual != expected:
            reasons.append(f"BONSAI_CONFIG_{key.upper()}_DRIFT")

    active = properties.get("ActiveState")
    main_pid_raw = properties.get("MainPID")
    control_group = properties.get("ControlGroup", "")
    try:
        main_pid = _uint(main_pid_raw)
    except ValueError:
        main_pid = -1

    if active == "inactive":
        if main_pid != 0 or control_group:
            reasons.append("BONSAI_INACTIVE_IDENTITY_INCONSISTENT")
    elif active == "active":
        if main_pid <= 0 or not control_group:
            reasons.append("BONSAI_ACTIVE_IDENTITY_UNVERIFIED")
            effective = {"status": "HOLD", "values": None}
        else:
            try:
                names = {
                    "MemoryHigh": "memory.high",
                    "MemoryMax": "memory.max",
                    "MemorySwapMax": "memory.swap.max",
                }
                values = {
                    key: _uint(_cgroup_file(cgroup_root, control_group, filename).read_text().strip())
                    for key, filename in names.items()
                }
                effective_mismatches = [
                    key for key in names if values[key] != BONSAI_SERVICE_POLICY[key]
                ]
                effective = {
                    "status": "HOLD" if effective_mismatches else "PASS",
                    "values": values,
                }
                for key in effective_mismatches:
                    reasons.append(f"BONSAI_EFFECTIVE_{key.upper()}_DRIFT")
            except (OSError, ValueError):
                effective = {"status": "HOLD", "values": None}
                reasons.append("BONSAI_EFFECTIVE_CGROUP_UNVERIFIED")
    else:
        effective = {"status": "HOLD", "values": None}
        reasons.append("BONSAI_SERVICE_STATE_TRANSITIONAL")

    return {
        "status": "HOLD" if reasons else "PASS",
        "unit": properties.get("Id"),
        "active_state": active,
        "main_pid": main_pid if main_pid >= 0 else None,
        "control_group": control_group or None,
        "configured": {"status": "HOLD" if any("CONFIG_" in r or r == "BONSAI_UNIT_NOT_LOADED" for r in reasons) else "PASS",
                       "values": configured},
        "effective": effective,
        "reasons": reasons,
    }


def inspect_launch_fingerprint(actual: str, expected: str) -> dict:
    """Compare the effective ExecStart fingerprint with its pinned allowlist."""
    valid = (isinstance(actual, str) and len(actual) == 64
             and isinstance(expected, str) and len(expected) == 64
             and actual == expected)
    return {
        "status": "PASS" if valid else "HOLD",
        "actual_sha256": actual if isinstance(actual, str) else None,
        "expected_sha256": expected if isinstance(expected, str) else None,
        "matches": valid,
    }

    
def inspect_gpu_memory(
    vram_total_bytes: object,
    vram_used_bytes: object,
    gtt_total_bytes: object,
    gtt_used_bytes: object,
) -> dict[str, object]:
    """Report available dedicated VRAM and shared GTT; reject invalid counters."""
    counters = (
        vram_total_bytes,
        vram_used_bytes,
        gtt_total_bytes,
        gtt_used_bytes,
    )
    if not all(
        isinstance(value, int) and not isinstance(value, bool) and value >= 0
        for value in counters
    ):
        return {"status": "HOLD", "reasons": ["GPU_MEMORY_METRICS_INVALID"]}
    vram_total, vram_used, gtt_total, gtt_used = (
        int(value) for value in counters
    )
    if (
        vram_total == 0
        or gtt_total == 0
        or vram_used > vram_total
        or gtt_used > gtt_total
    ):
        return {"status": "HOLD", "reasons": ["GPU_MEMORY_METRICS_INVALID"]}
    return {
        "status": "PASS",
        "vram_total_bytes": vram_total,
        "vram_used_bytes": vram_used,
        "vram_available_bytes": vram_total - vram_used,
        "gtt_total_bytes": gtt_total,
        "gtt_used_bytes": gtt_used,
        "gtt_available_bytes": gtt_total - gtt_used,
        "reasons": [],
    }
