#!/usr/bin/env python3
"""Read-only TPM EK identity and NV enrollment preflight.

The identity mode derives a transient standard EK public key and relies on
TPM2TOOLS_AUTOFLUSH; reserve/verify also inspect public NV metadata and, in
verify mode, authenticated initial NV values. No persistent TPM state is changed.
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
from assistx.heavy_tombstone_tpm_preflight import (  # noqa: E402
    TPMPreflightInputError,
    inspect_enrollment_plan,
    inspect_tpm_ek_identity,
)


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only TPM NV enrollment preflight; never provisions")
    parser.add_argument("--counter-index", type=lambda value: int(value, 0))
    parser.add_argument("--extend-index", type=lambda value: int(value, 0))
    parser.add_argument("--mode", choices=("identify", "reserve", "verify"), default="identify")
    parser.add_argument("--owner-auth-file", type=Path)
    parser.add_argument("--expected-ek-public-sha256")
    parser.add_argument("--ek-algorithm", choices=("rsa", "ecc"), default="rsa")
    parser.add_argument("--expected-extend-genesis-sha256")
    parser.add_argument("--tcti", default="device:/dev/tpmrm0")
    parser.add_argument("--executable-dir", type=Path)
    args = parser.parse_args()
    try:
        runner = TPM2ToolsCommandRunner(tcti=args.tcti, executable_dir=args.executable_dir)
        if args.mode == "identify":
            report = inspect_tpm_ek_identity(runner, algorithm=args.ek_algorithm)
        else:
            if args.counter_index is None or args.extend_index is None or args.owner_auth_file is None:
                raise TPMPreflightInputError("reserve_or_verify_requires_both_indices_and_owner_auth_file")
            report = inspect_enrollment_plan(
                runner,
                counter_index=args.counter_index,
                extend_index=args.extend_index,
                mode=args.mode,
                owner_auth_file=str(args.owner_auth_file),
                expected_extend_genesis_sha256=args.expected_extend_genesis_sha256,
                expected_ek_public_sha256=args.expected_ek_public_sha256,
                ek_algorithm=args.ek_algorithm,
            )
    except (TPMPreflightInputError, QueueUnavailable, ValueError) as exc:
        report = {
            "schema": (
                "assistx-tpm-ek-identity-preflight/v1"
                if args.mode == "identify"
                else "assistx-tpm-nv-enrollment-preflight/v1"
            ),
            "mode": args.mode,
            "decision": "HOLD",
            "reason": str(exc)
            if isinstance(exc, TPMPreflightInputError)
            else "tpm_inventory_or_configuration_unavailable",
            "persistent_tpm_state_modified": False,
            "persistent_handles_modified": False,
            "provisioning_performed": False,
            "nv_indices_modified": False,
            "production_enablement_authorized": False,
        }
    print(json.dumps(report, sort_keys=True))
    return (
        0
        if report["decision"]
        in {
            "EK_PUBLIC_KEY_DERIVED_REQUIRES_INDEPENDENT_PIN_REVIEW",
            "READY_FOR_EXPLICIT_OPERATOR_PROVISIONING",
            "PUBLIC_METADATA_MATCH_AUTHENTICATED_READBACK_REQUIRED",
        }
        else 2
    )


if __name__ == "__main__":
    raise SystemExit(main())
