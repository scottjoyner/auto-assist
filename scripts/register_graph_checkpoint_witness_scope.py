#!/usr/bin/env python3
"""Operator-local, create-only registration of one checkpoint witness scope."""
import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from assistx.heavy_agent_graph_tpm import TPM2NVExtendGuard, TPMEventJournal, TPMEventJournalWitnessAuthority
from assistx.heavy_agent_graph_witness import (
    SQLiteWitnessAuthority,
    TPM2ToolsNvCounter,
    TPMAnchoredSQLiteWitnessAuthority,
)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", required=True,
                        help="Private witness-authority directory on the authority host.")
    parser.add_argument("--checkpoint-id", required=True)
    parser.add_argument("--epoch", required=True, type=int)
    parser.add_argument("--identity-sha256", required=True)
    parser.add_argument("--tpm-index", type=lambda value: int(value, 0))
    parser.add_argument("--tpm-index-auth-file")
    parser.add_argument("--tpm-tcti", default="device:/dev/tpmrm0")
    parser.add_argument("--tpm-extend-index", type=lambda value: int(value, 0))
    parser.add_argument("--tpm-extend-auth-file")
    parser.add_argument("--tpm-extend-device", default="/dev/tpmrm0")
    parser.add_argument("--tpm-event-journal-name", default="graph-checkpoint-tpm-events.sqlite3")
    args = parser.parse_args()
    if not Path(args.directory).is_absolute():
        parser.error("--directory must be an absolute path")
    if (not args.checkpoint_id or len(args.checkpoint_id) > 256
            or args.epoch < 1 or args.epoch >= 2**63
            or not re.fullmatch(r"[0-9a-f]{64}", args.identity_sha256)):
        parser.error("invalid immutable checkpoint scope")
    if (args.tpm_index is None) != (args.tpm_index_auth_file is None):
        parser.error("--tpm-index and --tpm-index-auth-file must be supplied together")
    if (args.tpm_extend_index is None) != (args.tpm_extend_auth_file is None):
        parser.error("--tpm-extend-index and --tpm-extend-auth-file must be supplied together")
    if args.tpm_index is not None and args.tpm_extend_index is not None:
        parser.error("choose one TPM guard mode: NV counter or NV Extend")
    if (Path(args.tpm_event_journal_name).name != args.tpm_event_journal_name
            or args.tpm_event_journal_name in ("", ".", "..")):
        parser.error("--tpm-event-journal-name must be a filename inside the witness directory")
    journal_path = Path(args.directory) / args.tpm_event_journal_name
    if args.tpm_extend_index is None and journal_path.exists():
        parser.error("TPM event journal exists; refusing startup without NV Extend mode")
    authority = SQLiteWitnessAuthority(
        args.directory, allow_tpm_guard=args.tpm_index is not None
    )
    if args.tpm_index is not None:
        counter = TPM2ToolsNvCounter(
            args.tpm_index,
            lock_path=Path(args.directory) / "graph-witness-tpm-counter.lock",
            tcti=args.tpm_tcti,
            index_auth_file=args.tpm_index_auth_file,
        )
        authority = TPMAnchoredSQLiteWitnessAuthority(authority, counter)
    elif args.tpm_extend_index is not None:
        guard = TPM2NVExtendGuard(
            args.tpm_extend_index, auth_file=args.tpm_extend_auth_file,
            device=args.tpm_extend_device,
        )
        journal = TPMEventJournal(journal_path, guard)
        authority = TPMEventJournalWitnessAuthority(authority, journal)
    outcome = authority.register_scope(
        args.checkpoint_id, args.epoch, args.identity_sha256)
    print(json.dumps({
        "status": outcome,
        "checkpoint_id": args.checkpoint_id,
        "epoch": args.epoch,
        "identity_sha256": args.identity_sha256,
        "remote_registration_api": False,
        "tpm_counter_guard": args.tpm_index is not None,
        "tpm_extend_guard": args.tpm_extend_index is not None,
    }, sort_keys=True))


if __name__ == "__main__":
    main()
