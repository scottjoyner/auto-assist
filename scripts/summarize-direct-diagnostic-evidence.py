#!/usr/bin/env python3
"""Read and summarize one bounded diagnostic evidence file; no graph writes."""
import argparse
import json
from pathlib import Path

from assistx.direct_diagnostic_evidence import summarize


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('evidence', type=Path)
    args = parser.parse_args()
    try:
        report = summarize(args.evidence)
    except (OSError, ValueError, TypeError):
        parser.exit(2, 'invalid or unavailable diagnostic evidence\n')
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
