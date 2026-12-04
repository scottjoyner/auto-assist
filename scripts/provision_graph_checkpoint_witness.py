#!/usr/bin/env python3
"""Provision a fresh witness authority; never overwrites existing custody."""
import argparse
import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from assistx.heavy_agent_graph_tpm import TPM2NVExtendGuard, TPMEventJournalWitnessAuthority
from assistx.heavy_agent_graph_witness import (
    SQLiteWitnessAuthority,
    TPM2ToolsNvCounter,
    TPMAnchoredSQLiteWitnessAuthority,
)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", required=True)
    parser.add_argument("--tpm-index", type=lambda value:int(value,0))
    parser.add_argument("--tpm-baseline", type=int)
    parser.add_argument("--tpm-tcti", default="device:/dev/tpmrm0")
    parser.add_argument("--tpm-index-auth-file")
    parser.add_argument("--tpm-extend-index", type=lambda value: int(value, 0))
    parser.add_argument("--tpm-extend-auth-file")
    parser.add_argument("--tpm-extend-device", default="/dev/tpmrm0")
    parser.add_argument("--tpm-event-journal-name", default="graph-checkpoint-tpm-events.sqlite3")
    args = parser.parse_args()
    if not Path(args.directory).is_absolute():
        parser.error("--directory must be an absolute path")
    if (args.tpm_index is None) != (args.tpm_baseline is None):
        parser.error("--tpm-index and --tpm-baseline must be supplied together")
    if (args.tpm_index is None) != (args.tpm_index_auth_file is None):
        parser.error("--tpm-index and --tpm-index-auth-file must be supplied together")
    if (args.tpm_extend_index is None) != (args.tpm_extend_auth_file is None):
        parser.error("--tpm-extend-index and --tpm-extend-auth-file must be supplied together")
    if args.tpm_index is not None and args.tpm_extend_index is not None:
        parser.error("choose one TPM guard mode: NV counter or NV Extend")
    if (Path(args.tpm_event_journal_name).name != args.tpm_event_journal_name
            or args.tpm_event_journal_name in ("", ".", "..")):
        parser.error("--tpm-event-journal-name must be a filename inside the witness directory")
    if args.tpm_extend_index is None and (
            Path(args.directory) / args.tpm_event_journal_name).exists():
        parser.error("TPM event journal exists; refusing provisioning without NV Extend mode")
    if args.tpm_extend_index is not None:
        guard = TPM2NVExtendGuard(
            args.tpm_extend_index, auth_file=args.tpm_extend_auth_file,
            device=args.tpm_extend_device,
        )
        authority = TPMEventJournalWitnessAuthority.provision(
            args.directory, guard, journal_name=args.tpm_event_journal_name
        )
    else:
        authority = SQLiteWitnessAuthority.provision(args.directory)
        if args.tpm_index is not None:
            counter = TPM2ToolsNvCounter(args.tpm_index,
                lock_path=Path(args.directory)/"graph-witness-tpm-counter.lock",
                tcti=args.tpm_tcti, index_auth_file=args.tpm_index_auth_file)
            authority = TPMAnchoredSQLiteWitnessAuthority(
                authority, counter, counter_baseline=args.tpm_baseline)
    public_key = authority.public_key
    print(json.dumps({
        "public_key_hex": public_key.hex(),
        "public_key_sha256": hashlib.sha256(public_key).hexdigest(),
        "directory": str(authority.root),
        "private_key_path": str(authority.key_path),
        "database_path": str(authority.db_path),
        "tpm_monotonic_counter": args.tpm_index is not None,
        "tpm_nv_index": args.tpm_index,
        "tpm_counter_baseline": args.tpm_baseline,
        "tpm_nv_extend": args.tpm_extend_index is not None,
        "tpm_extend_index": args.tpm_extend_index,
        "tpm_event_journal_name": (
            args.tpm_event_journal_name if args.tpm_extend_index is not None else None
        ),
        "tpm_anchor_capability": args.tpm_extend_index is not None or args.tpm_index is not None,
        "note": "Keep the private key and database on a separately administered witness host."
    }, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
