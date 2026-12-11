#!/usr/bin/env python3
"""Collect or explicitly import a verified Magnitude Strata journal snapshot."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from assistx.neo4j_client import Neo4jClient  # noqa: E402
from assistx.strata_journal_ingestion import collect_export, import_export, load_export  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    collect = commands.add_parser("collect", help="fetch a complete authenticated journal snapshot")
    collect.add_argument("--base-url", default=os.environ.get("MAGNITUDE_ICN_BASE_URL", ""))
    collect.add_argument("--token-env", default="MAGNITUDE_ICN_AUTH_TOKEN")
    collect.add_argument("--journal-id", required=True)
    collect.add_argument("--output", type=Path, required=True)
    collect.add_argument("--page-limit", type=int, default=32)

    verify = commands.add_parser("verify", help="verify an existing archive without graph writes")
    verify.add_argument("--archive", type=Path, required=True)
    verify.add_argument("--journal-id")

    apply = commands.add_parser("import", help="import verified historical evidence into Neo4j")
    apply.add_argument("--archive", type=Path, required=True)
    apply.add_argument("--journal-id", required=True)
    apply.add_argument("--apply", action="store_true", help="required explicit graph-write authorization")

    args = parser.parse_args()
    archive_key = os.environ.get("ASSISTX_STRATA_ARCHIVE_HMAC_KEY", "")
    if args.command == "collect":
        token = os.environ.get(args.token_env, "")
        if not args.base_url:
            parser.error("--base-url or MAGNITUDE_ICN_BASE_URL is required")
        result = collect_export(
            args.base_url, token, args.journal_id, args.output, page_limit=args.page_limit, archive_key=archive_key
        )
        print(json.dumps(result, sort_keys=True))
        return 0

    if args.command == "verify":
        rows, manifest = load_export(args.archive, args.journal_id, archive_key)
        print(
            json.dumps(
                {
                    "journal_id": manifest["journal_id"],
                    "receipts": len(rows),
                    "journal_head": manifest["journal_head"],
                    "production_admission": False,
                    "independent_replay_verified": False,
                    "graph_write_performed": False,
                },
                sort_keys=True,
            )
        )
        return 0

    if not args.apply:
        parser.error("import requires explicit --apply")
    neo = Neo4jClient()
    try:
        with neo._session() as session:
            result = import_export(session, args.archive, args.journal_id, archive_key)
        print(json.dumps(result, sort_keys=True))
    finally:
        neo.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
