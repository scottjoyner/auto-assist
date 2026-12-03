#!/usr/bin/env python3
"""Independent read-only Bonsai admission report; never dispatches inference."""
from __future__ import annotations

import json
import runpy
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from assistx.r9700_admission import (  # noqa: E402
    inspect_bonsai_service_policy,
    inspect_gpu_memory,
    inspect_launch_fingerprint,
    parse_systemd_properties,
)

LEGACY = runpy.run_path("/home/scott/.local/libexec/fleet-r9700-admission-v1.py")
LEASE = runpy.run_path("/home/scott/.local/libexec/fleet-r9700-launch-lease-v1.py")
BASE = "/home/scott/.local/libexec/fleet-launch-pressure-guard-v1.py"
UNIT, PORT, EXPECTED_FINGERPRINT = LEASE["PROFILES"]["bonsai"]
SERVICE_FIELDS = (
    "Id", "LoadState", "ActiveState", "MainPID", "ControlGroup",
    "MemoryAccounting", "MemoryHigh", "MemoryMax", "MemorySwapMax",
)


def collect_service_properties() -> dict[str, str]:
    args = ["systemctl", "--user", "show", UNIT, "--no-pager"]
    args.extend(f"-p{field}" for field in SERVICE_FIELDS)
    result = subprocess.run(args, capture_output=True, text=True, timeout=5, check=True)
    return parse_systemd_properties(result.stdout)


def main() -> int:
    reasons: list[str] = []
    report: dict = {
        "profile": "bonsai",
        "status": "HOLD",
        "dispatch_authorized": False,
        "service_policy": None,
        "launch_configuration": None,
        "neo4j_policy": None,
        "gpu_memory": None,
        "metrics_bytes": None,
        "budgets_provisional": True,
    }
    try:
        service = inspect_bonsai_service_policy(collect_service_properties())
        report["service_policy"] = service
        reasons.extend(service["reasons"])

        actual_fingerprint = LEASE["fingerprint"](LEASE["sysprop"](UNIT, "ExecStart"))
        launch = inspect_launch_fingerprint(actual_fingerprint, EXPECTED_FINGERPRINT)
        report["launch_configuration"] = launch
        if not launch["matches"]:
            reasons.append("LAUNCH_CONFIGURATION_DRIFT")

        base = subprocess.run(["/usr/bin/python3", BASE], capture_output=True,
                              text=True, timeout=5)
        if base.returncode or base.stdout.strip() != "FLEET_LAUNCH_PASS":
            reasons.append("BASE_HOST_GUARD_HOLD")

        metrics, neo4j = LEGACY["collect"]()
        gtt_total = int((LEGACY["PCI"] / "mem_info_gtt_total").read_text().strip())
        gpu_memory = inspect_gpu_memory(
            metrics[1], metrics[2], gtt_total, metrics[3]
        )
        report["gpu_memory"] = gpu_memory
        if gpu_memory["status"] != "PASS":
            reasons.extend(gpu_memory["reasons"])
        neo_swap = int(neo4j.get("child", {}).get("memory.swap.current", "-1"))
        neo_limit = neo4j.get("scope_swap_max")
        neo_reasons = list(neo4j.get("blockers", []))
        if not neo4j.get("effective_zero_swap") or neo_limit != "0":
            neo_reasons.append("NEO4J_SWAP_POLICY_DRIFT")
        if neo_swap < 0 or neo_swap > 64 * 1024**2:
            neo_reasons.append("NEO4J_RESIDUAL_SWAP")
        neo_reasons = list(dict.fromkeys(neo_reasons))
        report["neo4j_policy"] = {
            "status": "HOLD" if neo_reasons else "PASS",
            "cgroup": neo4j.get("cgroup"),
            "blockers": neo_reasons,
            "effective_zero_swap": neo4j.get("effective_zero_swap"),
            "scope_swap_max": neo_limit,
            "memory_swap_current": neo_swap,
        }
        reasons.extend(neo_reasons)
        reasons.extend(LEGACY["evaluate"]("bonsai", *metrics))
        report["metrics_bytes"] = dict(zip(
            ("host_available", "vram_total", "vram_used", "gtt_used",
             "neo4j_swap", "neo4j_effective_swap_policy_failure_flag"), metrics))
    except (OSError, ValueError, KeyError, TypeError, StopIteration,
            subprocess.SubprocessError) as exc:
        reasons.append("ADMISSION_EVIDENCE_UNAVAILABLE")
        report["collection_error"] = type(exc).__name__

    # Stable de-duplication preserves the first evidence source for each hold.
    reasons = list(dict.fromkeys(reasons))
    report["reasons"] = reasons
    report["status"] = "HOLD" if reasons else "PASS"
    print(json.dumps(report, sort_keys=True))
    return int(bool(reasons))


if __name__ == "__main__":
    raise SystemExit(main())
