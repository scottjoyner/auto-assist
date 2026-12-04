#!/usr/bin/env python3
"""Read-only TPM NV handle reservation/definition preflight.

This command only calls tpm2_nvreadpublic. It never provisions, reads private
NV contents, changes TPM state, or authorizes production retention.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from assistx.heavy_task_queue import QueueUnavailable  # noqa: E402
from assistx.heavy_tombstone_tpm_nv_anchor import TPM2ToolsCommandRunner  # noqa: E402
from assistx.heavy_tombstone_tpm_preflight import TPMPreflightInputError, inspect_enrollment_plan  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only TPM NV enrollment preflight; never provisions")
    parser.add_argument("--counter-index", required=True, type=lambda value: int(value, 0))
    parser.add_argument("--extend-index", required=True, type=lambda value: int(value, 0))
    parser.add_argument("--mode", choices=("reserve", "verify"), default="reserve")
    parser.add_argument("--owner-auth-file", required=True, type=Path)
    parser.add_argument("--expected-extend-genesis-sha256")
    parser.add_argument("--tcti", default="device:/dev/tpmrm0")
    parser.add_argument("--executable-dir", type=Path)
    args = parser.parse_args()
    try:
        runner = TPM2ToolsCommandRunner(tcti=args.tcti, executable_dir=args.executable_dir)
        report = inspect_enrollment_plan(
            runner,
            counter_index=args.counter_index,
            extend_index=args.extend_index,
            mode=args.mode,
            owner_auth_file=str(args.owner_auth_file),
            expected_extend_genesis_sha256=args.expected_extend_genesis_sha256,
        )
    except (TPMPreflightInputError, QueueUnavailable, ValueError) as exc:
        report = {
            "schema": "assistx-tpm-nv-enrollment-preflight/v1",
            "decision": "HOLD",
            "reason": str(exc)
            if isinstance(exc, TPMPreflightInputError)
            else "tpm_inventory_or_configuration_unavailable",
            "read_only": True,
            "provisioning_performed": False,
            "nv_indices_modified": False,
            "production_enablement_authorized": False,
        }
    print(json.dumps(report, sort_keys=True))
    return (
        0
        if report["decision"]
        in {
            "READY_FOR_EXPLICIT_OPERATOR_PROVISIONING",
            "PUBLIC_METADATA_MATCH_AUTHENTICATED_READBACK_REQUIRED",
        }
        else 2
    )


if __name__ == "__main__":
    raise SystemExit(main())
